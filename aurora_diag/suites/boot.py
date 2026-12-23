# SPDX-License-Identifier: MIT
"""Boot health verification suite: failed systemd units, kernel taint, oops/panic scan, SELinux."""

import re

from .. import services, suite, sysfs
from ..probe import timed

NAME = "boot"
ORDER = 10
TITLE = "Boot health"
DESCRIPTION = "Failed systemd units, GPU readiness, kernel taint, oops/panic scan, and SELinux state"
CELLS = ("boot",)

# Standard Linux kernel taint bitmask (Documentation/admin-guide/tainted-kernels.rst).
TAINT_FLAGS = {
    0: ("P", "proprietary module"),
    1: ("F", "module force-loaded"),
    2: ("S", "out-of-spec SMP"),
    3: ("R", "module force-unloaded"),
    4: ("M", "machine check exception"),
    5: ("B", "bad page"),
    6: ("U", "user-requested taint"),
    7: ("D", "kernel died (BUG/Oops)"),
    8: ("A", "ACPI table overridden"),
    9: ("W", "kernel warning"),
    10: ("C", "staging driver"),
    11: ("I", "firmware bug workaround"),
    12: ("O", "out-of-tree module"),
    13: ("E", "unsigned module"),
    14: ("L", "soft lockup"),
    15: ("K", "kernel live-patched"),
    16: ("X", "auxiliary taint"),
    17: ("T", "randstruct build"),
    18: ("N", "in-kernel test (KUnit)"),
}
SEVERE_TAINT_BITS = frozenset((4, 5, 7, 14))

FATAL_LOG_RE = re.compile(
    r"(?:\bKernel panic\b|\bInternal error:|\bUnable to handle kernel|"
    r"\bOops:|\bBUG:|SError Interrupt|\bgeneral protection fault\b|\bkernel BUG at\b)"
)
# "WARNING: file:line at function, CPU#n: ...", on older kernels "WARNING: CPU: n ... at file:line".
WARN_LOG_RE = re.compile(r"\bWARNING: (?:CPU: \d|.*\bat .+, CPU#\d)")
CUT_HERE_RE = re.compile(r"---\s*\[\s*cut here\s*\]\s*---")


def decode_taint(mask):
    """Return list of (bit, letter, label) for every set bit in /proc/sys/kernel/tainted."""
    if not isinstance(mask, int) or mask <= 0:
        return []
    flags = []
    bit = 0
    rem = mask
    while rem:
        if rem & 1:
            letter, desc = TAINT_FLAGS.get(bit, ("?", "bit %d" % bit))
            flags.append((bit, letter, desc))
        rem >>= 1
        bit += 1
    return flags


def _failed_units(timeout):
    rc, out, err_out, cmd_err = suite.run_cmd(
        ["systemctl", "--failed", "--no-legend", "--no-pager", "--plain"],
        timeout=timeout,
    )
    if cmd_err:
        if cmd_err.startswith("command not found"):
            return None, "systemctl not installed"
        return None, cmd_err
    if rc != 0:
        tail = (err_out or out).strip().splitlines()[-1:] or ["exit %d" % rc]
        return None, "systemctl --failed error: %s" % tail[0][:120]
    units = []
    for line in out.splitlines():
        parts = line.split()
        if parts:
            units.append(parts[0])
    return units, None


def _kernel_log(timeout):
    rc, out, _, cmd_err = suite.run_cmd(["dmesg", "--notime"], timeout=timeout)
    if cmd_err is None and rc == 0 and out.strip():
        return out.splitlines(), None
    rc2, out2, _, cmd_err2 = suite.run_cmd(
        ["journalctl", "-k", "-b", "0", "--no-pager", "-q", "-o", "cat"],
        timeout=timeout,
    )
    if cmd_err2 is None and rc2 == 0:
        if out2.strip():
            return out2.splitlines(), None
        return None, "no kernel messages available for this boot"
    return None, "dmesg/journalctl unreadable (needs root)"


def _selinux(timeout):
    enforce = sysfs.read("/sys/fs/selinux/enforce")
    if enforce == "1":
        return "Enforcing", "sysfs"
    if enforce == "0":
        # Kernels with CONFIG_SECURITY_SELINUX=y expose enforce=0 on Debian/Arch
        # even when no SELinux policy is loaded; treat policy-less systems as inactive.
        has_policy = (
            sysfs.exists("/sys/fs/selinux/policy")
            or sysfs.exists("/etc/selinux/config")
        )
        if not has_policy:
            return None, None
        return "Permissive", "sysfs"
    rc, out, _, cmd_err = suite.run_cmd(["getenforce"], timeout=timeout)
    if cmd_err is None and rc == 0 and out.strip():
        val = out.strip()
        if val.lower() == "disabled":
            cfg = sysfs.read("/etc/selinux/config") or ""
            m = re.search(r"^\s*SELINUX\s*=\s*(\S+)", cfg, re.M)
            if m and m.group(1).lower() in ("enforcing", "permissive"):
                return "Disabled (configured %s)" % m.group(1).lower(), "config"
            return None, None
        return val, "getenforce"
    cfg = sysfs.read("/etc/selinux/config") or ""
    m = re.search(r"^\s*SELINUX\s*=\s*(\S+)", cfg, re.M)
    if m and m.group(1).lower() in ("enforcing", "permissive"):
        return "Disabled (configured %s)" % m.group(1).lower(), "config"
    return None, None


def run(machine, options):
    timeout = min(float((options or {}).get("timeout", 15.0)), 10.0)
    checks = []
    details = {}

    # 1. Failed systemd units
    failed_res, ferr = timed(_failed_units, timeout, timeout)
    if ferr:
        checks.append(suite.row("boot.failed_units", "warn", "probe " + ferr, cell="boot"))
        details["failed_units"] = {"error": ferr}
    else:
        failed, fmsg = failed_res
        if failed is None:
            lvl = "skip" if fmsg == "systemctl not installed" else "warn"
            checks.append(suite.row("boot.failed_units", lvl, fmsg or "systemctl unavailable", cell="boot"))
            details["failed_units"] = None if lvl == "skip" else {"error": fmsg}
        elif failed:
            checks.append(suite.row(
                "boot.failed_units",
                "fail",
                "%d failed unit(s): %s" % (len(failed), ", ".join(failed[:8])),
                cell="boot",
            ))
            details["failed_units"] = failed
        else:
            checks.append(suite.row("boot.failed_units", "pass", "0 failed systemd units", cell="boot"))
            details["failed_units"] = []

    ready, reason = services.gpu_ready(min(timeout, 3))
    checks.append(suite.row("boot.gpu_ready", ready, "%s: %s" % (services.GPU_READY, reason), cell="boot"))

    # 2. Kernel taint flags
    taint = sysfs.read_int("/proc/sys/kernel/tainted")
    if taint is None:
        checks.append(suite.row("boot.taint", "skip", "/proc/sys/kernel/tainted unreadable", cell="boot"))
        details["tainted"] = None
    elif taint == 0:
        checks.append(suite.row("boot.taint", "pass", "kernel untainted (0)", cell="boot"))
        details["tainted"] = {"mask": 0, "flags": []}
    elif taint == 4 and getattr(machine, "apple", False):
        # Linux arm64 sets TAINT_CPU_OUT_OF_SPEC (S, bit 2) on Apple silicon heterogeneous P/E cores.
        checks.append(suite.row(
            "boot.taint", "pass",
            "tainted 4 (S:out-of-spec SMP, expected on Apple silicon heterogeneous cores)",
            cell="boot",
        ))
        details["tainted"] = {"mask": taint, "flags": ["S"], "severe": False, "expected_hetero_smp": True}
    else:
        flags = decode_taint(taint)
        severe = [f for f in flags if f[0] in SEVERE_TAINT_BITS]
        desc = ", ".join("%s:%s" % (f[1], f[2]) for f in flags[:5])
        lvl = "fail" if severe else "warn"
        checks.append(suite.row("boot.taint", lvl, "tainted %d (%s)" % (taint, desc), cell="boot"))
        details["tainted"] = {"mask": taint, "flags": [f[1] for f in flags], "severe": bool(severe)}

    # 3. Kernel oops / panic / BUG / warning scan
    klog_res, kerr = timed(_kernel_log, timeout, timeout)
    if kerr:
        checks.append(suite.row("boot.oops", "skip", "kernel log " + kerr, cell="boot"))
        details["kernel_log"] = {"readable": False}
    else:
        klog, kmsg = klog_res
        if klog is None:
            checks.append(suite.row("boot.oops", "skip", kmsg or "kernel log unreadable", cell="boot"))
            details["kernel_log"] = {"readable": False}
        else:
            fatals = [ln.strip()[:160] for ln in klog if FATAL_LOG_RE.search(ln)]
            # The line that says where, or only its "cut here" when that is all there is.
            warns = [ln.strip()[:160] for ln in klog if WARN_LOG_RE.search(ln)] or \
                    [ln.strip()[:160] for ln in klog if CUT_HERE_RE.search(ln)]
            details["kernel_log"] = {
                "readable": True,
                "fatal_count": len(fatals),
                "warn_count": len(warns),
                "fatals": fatals[:5],
                "warns": warns[:5],
            }
            if fatals:
                checks.append(suite.row(
                    "boot.oops",
                    "fail",
                    "%d kernel oops/BUG/panic line(s): %s" % (len(fatals), fatals[0][:120]),
                    cell="boot",
                ))
            elif warns:
                checks.append(suite.row(
                    "boot.oops",
                    "warn",
                    "0 oops/panics, %d kernel WARNING trace(s): %s" % (len(warns), warns[0][:120]),
                    cell="boot",
                ))
            else:
                checks.append(suite.row("boot.oops", "pass", "0 kernel oops/BUG/panic or WARNING traces", cell="boot"))

    # 4. SELinux state
    se_res, se_err = timed(_selinux, timeout, timeout)
    if se_err:
        checks.append(suite.row("boot.selinux", "warn", "SELinux probe " + se_err, cell="boot"))
        details["selinux"] = {"error": se_err}
    else:
        state, src = se_res
        details["selinux"] = {"state": state, "source": src}
        if state is None:
            checks.append(suite.row("boot.selinux", "skip", "SELinux not active on this distribution", cell="boot"))
        elif state.lower() == "enforcing":
            checks.append(suite.row("boot.selinux", "pass", "SELinux Enforcing", cell="boot"))
        else:
            checks.append(suite.row("boot.selinux", "warn", "SELinux %s" % state, cell="boot"))

    res, _, _ = suite.summarize(checks)
    hv = {"pass": "working", "warn": "partial", "fail": "broken", "skip": "untested"}[res]
    summary_parts = []
    if isinstance(details.get("failed_units"), list):
        summary_parts.append("%d failed units" % len(details["failed_units"]))
    if ready in ("warn", "fail"):
        summary_parts.append("GPU readiness " + ready)
    if isinstance(details.get("tainted"), dict):
        summary_parts.append("taint=%d" % details["tainted"]["mask"])
    if isinstance(details.get("kernel_log"), dict) and details["kernel_log"].get("readable"):
        summary_parts.append("oops=%d" % details["kernel_log"]["fatal_count"])
    se_state = (details.get("selinux") or {}).get("state")
    if se_state:
        summary_parts.append("SELinux=%s" % se_state)
    cells = {
        "boot": suite.cell(res, hv, ", ".join(summary_parts) or res, passive=True),
    }
    return {"checks": checks, "cells": cells, "details": details}
