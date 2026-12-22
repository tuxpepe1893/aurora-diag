# SPDX-License-Identifier: MIT
"""Security and boot-chain verification suite: stub 27.2, secure boot, fwupd HSI, TPM, AES."""

import json
import os
import re

from .. import suite, sysfs
from ..probe import timed

NAME = "security"
ORDER = 150
TITLE = "Security & Firmware"
DESCRIPTION = "Firmware and Aura versions, boot-chain evidence, UEFI Secure Boot, fwupd HSI, TPM and SEP, hardware AES"
CELLS = ("stub-272", "secure-boot", "device-security", "boot-attestation", "crypto-aes")


def _chosen_str(*keys):
    for base in ("/sys/firmware/devicetree/base/chosen", "/proc/device-tree/chosen"):
        if not sysfs.isdir(base):
            continue
        for k in keys:
            vals = sysfs.dt_strings(base + "/" + k)
            if vals and vals[0]:
                return vals[0].strip()
    return None


def _fw_tuple(ver):
    if not ver:
        return None
    # A malformed value beginning with a release number is not a confirmed release.
    m = re.fullmatch(r"([0-9]{1,3})\.([0-9]{1,3})(?:\.([0-9]{1,3}))?(?: beta| RC)?", ver.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _firmware_info():
    return {
        "os_fw": _chosen_str("aurora,os-fw-version", "asahi,os-fw-version"),
        "system_fw": _chosen_str("aurora,system-fw-version", "asahi,system-fw-version"),
        "aura_stage1": _chosen_str("aurora,aura-stage1-version", "asahi,m1n1-stage1-version"),
        "aura_stage2": _chosen_str("aurora,aura-stage2-version", "asahi,m1n1-stage2-version"),
        "iboot1": _chosen_str("aurora,iboot1-version", "asahi,iboot1-version"),
        "iboot2": _chosen_str("aurora,iboot2-version", "asahi,iboot2-version"),
        "uboot": _chosen_str("u-boot,version"),
    }


def _efi_u8(prefix):
    # Four efivarfs attribute bytes and one Boolean in the EFI global namespace.
    path = "/sys/firmware/efi/efivars/" + prefix + "-8be4df61-93ca-11d2-aa0d-00e098032b8c"
    try:
        with open(sysfs.root(path), "rb") as f:
            raw = f.read(6)
    except OSError:
        return None
    return raw[4] if len(raw) == 5 and raw[4] in (0, 1) else None


def _lockdown_mode():
    raw = sysfs.read("/sys/kernel/security/lockdown") or ""
    selected = re.findall(r"\[([^\]]+)\]", raw)
    return selected[0] if len(selected) == 1 and selected[0] in (
        "none", "integrity", "confidentiality") else None


def _verified_measurements(text):
    """Check the handoff evidence without exporting image or key digests."""
    required = {("stage1", "next-stage"), ("stage2", "payloads"), ("stage2", "kernel"),
                ("stage2", "dtb"), ("u-boot", "efi-image")}
    seen = set()
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) != 5:
            return False
        stage, policy, component, verdict, digest = fields
        if policy != "enforce" or verdict != "verified":
            return False
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or digest == "0" * 64:
            return False
        key = (stage, component)
        if key not in required and key != ("stage2", "initramfs"):
            return False
        # U-Boot can verify more than one EFI image during a boot.
        if key in seen and key != ("u-boot", "efi-image"):
            return False
        seen.add(key)
    return required <= seen


def _boot_chain():
    base = "/sys/firmware/aurora/boot_security/"
    if not sysfs.isdir(base):
        return None

    def value(field, allowed):
        raw = sysfs.read(base + field)
        return raw if raw in allowed else None

    stages = ("stage1", "stage2", "u-boot")
    policies = {}
    for entry in (sysfs.read(base + "policy") or "").split(","):
        fields = entry.split()
        if (len(fields) != 2 or fields[0] not in stages or fields[0] in policies
                or fields[1] not in ("enforce", "audit", "off")):
            policies = {}
            break
        policies[fields[0]] = fields[1]
    flavour = sysfs.dt_strings("/sys/firmware/devicetree/base/chosen/aurora,boot-security/flavour")
    record = {
        "state": value("state", ("verified", "partial", "unverified", "none")),
        "advisory": value("advisory", ("0", "1")),
        "stage1_flavour": value("stage1_flavour", ("secure", "dev")),
        "stage2_flavour": flavour[0] if flavour in (["secure"], ["dev"]) else None,
        "uefi_secure_boot": value("uefi_secure_boot", ("enforcing", "audit", "off")),
        "policies": policies,
        "measurements_verified": _verified_measurements(sysfs.read(base + "measurements")),
    }
    record["reports_enforcement"] = (
        record["state"] == "verified" and record["advisory"] == "0"
        and record["stage1_flavour"] == record["stage2_flavour"] == "secure"
        and record["uefi_secure_boot"] == "enforcing"
        and all(policies.get(stage) == "enforce" for stage in stages)
        and record["measurements_verified"]
    )
    return record


def _daemon_hsi(timeout):
    """Current fwupdmgr JSON omits the overall rating GNOME reads separately."""
    rc, out, _, err = suite.run_cmd([
        "busctl", "--system", "--auto-start=no", "--json=short", "get-property",
        "org.freedesktop.fwupd", "/", "org.freedesktop.fwupd", "HostSecurityId",
    ], timeout=min(timeout, 1.0))
    if err or rc:
        return None
    try:
        prop = json.loads(out)
    except ValueError:
        return None
    if isinstance(prop, dict) and prop.get("type") == "s":
        return prop.get("data")
    return None


def _security_attributes(attrs):
    """Keep the check IDs and verdicts, never device IDs, events or free text."""
    if not isinstance(attrs, list):
        return None
    rows = []
    for attr in attrs:
        if not isinstance(attr, dict):
            return None
        flags = attr.get("Flags", [])
        if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
            return None
        key = attr.get("AppstreamId") or attr.get("AppStreamId")
        if not isinstance(key, str) or not re.fullmatch(r"org\.fwupd\.hsi\.[A-Za-z0-9_.-]{1,96}", key):
            key = None
        # fwupd omits HsiResult for some missing-data rows. Keep the other checks.
        result = attr.get("HsiResult", "unknown" if "missing-data" in flags else None)
        if not isinstance(result, str) or not re.fullmatch(r"[a-z0-9-]{1,48}", result):
            return None
        # Results are check-specific. For example, Uefi.Db "not-found" can
        # be a success; for Tpm.Version20 the same result is not a success.
        missing = "missing-data" in flags
        rows.append({"id": key, "result": result, "missing_data": missing,
                     "success": "success" in flags and not missing})
    return rows


def _device_security(timeout):
    for tool, args in (
        ("fwupdmgr", ["fwupdmgr", "security", "--json", "--no-authenticate"]),
        ("fwupdtool", ["fwupdtool", "security", "--json"]),
    ):
        rc, out, _, err = suite.run_cmd(args, timeout=timeout)
        if err and err.startswith("command not found"):
            continue
        if err:
            return {"tool": tool, "error": err}
        if not out.strip():
            return {"tool": tool, "error": "empty output (rc=%s)" % rc}
        try:
            parsed = json.loads(out)
        except ValueError:
            return {"tool": tool, "error": "invalid JSON"}
        if not isinstance(parsed, dict):
            return {"tool": tool, "error": "malformed JSON"}
        if isinstance(parsed.get("Error"), dict):
            msg = parsed["Error"].get("Message") or "fwupd security error"
            return {"tool": tool, "error": str(msg)[:120]}
        if rc != 0:
            return {"tool": tool, "error": "security command failed (rc=%s)" % rc}
        attrs = parsed.get("SecurityAttributes")
        if attrs is None:
            attrs = parsed.get("HostSecurityAttributes") or parsed.get("HostSecurityAttrs")
        rows = _security_attributes(attrs)
        if not rows:
            return {"tool": tool, "error": "no usable security attributes reported"}
        hsi = parsed.get("HostSecurityId") or parsed.get("Hsi")
        if not hsi and tool == "fwupdmgr":
            hsi = _daemon_hsi(timeout)
        if not isinstance(hsi, str) or not re.fullmatch(r"HSI:[A-Za-z0-9:._!+\-\[\]() ]{1,88}", hsi):
            hsi = None
        return {
            "tool": tool,
            "hsi": hsi,
            "attr_count": len(rows),
            "passed_count": sum(row["success"] for row in rows),
            "missing_count": sum(row["missing_data"] for row in rows),
            "attributes": rows,
        }
    return None


def _tpm_attestation():
    tpms = sorted(e for e in sysfs.listdir("/sys/class/tpm") if re.fullmatch(r"tpm\d+", e))
    evlog = None
    evlog_path = "/sys/kernel/security/tpm0/binary_bios_measurements"
    if sysfs.exists(evlog_path):
        try:
            evlog = os.path.getsize(sysfs.root(evlog_path))
        except OSError:
            evlog = 0
    return {"tpms": tpms, "event_log_bytes": evlog,
            "sep_attest_present": sysfs.exists("/dev/sep-attest")}


def _crypto_aes():
    raw = sysfs.read("/proc/crypto", limit=131072) or ""
    apple_drvs = []
    ce_drvs = []
    cur_name = None
    cur_drv = None
    for line in raw.splitlines() + [""]:
        if not line.strip():
            if cur_name and cur_drv and "aes" in (cur_name + " " + cur_drv).lower():
                if "apple" in cur_drv.lower():
                    if cur_drv not in apple_drvs:
                        apple_drvs.append(cur_drv)
                elif "-ce" in cur_drv.lower() or "ce-" in cur_drv.lower():
                    if cur_drv not in ce_drvs:
                        ce_drvs.append(cur_drv)
            cur_name = cur_drv = None
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "name":
                cur_name = v
            elif k == "driver":
                cur_drv = v
    return {"apple_aes_drivers": sorted(apple_drvs), "arm_ce_drivers": sorted(ce_drvs)}


def run(machine, options):
    timeout = min(float((options or {}).get("timeout", 15.0)), 8.0)
    checks = []
    cells = {}
    details = {}

    # 1. Stub 27.2 + Aura stage versions
    fw, ferr = timed(_firmware_info, timeout)
    if ferr or fw is None:
        checks.append(suite.row("security.stub_fw", "skip", "firmware DT probe " + (ferr or "unavailable"), cell="stub-272"))
        cells["stub-272"] = suite.cell("skip", "untested", "firmware DT properties unreadable", passive=True)
    else:
        details["firmware"] = fw
        os_fw = fw.get("os_fw")
        sys_fw = fw.get("system_fw")
        st2 = fw.get("aura_stage2")
        os_t = _fw_tuple(os_fw)
        sys_t = _fw_tuple(sys_fw)
        meta = "os=%s sys=%s%s" % (os_fw or "?", sys_fw or "?", (", aura-s2=%s" % st2) if st2 else "")
        if os_t and sys_t and os_t >= (27, 2, 0) and sys_t >= (27, 2, 0):
            checks.append(suite.row("security.stub_fw", "pass", "27.2+ stub & system firmware (%s)" % meta, cell="stub-272"))
            cells["stub-272"] = suite.cell("pass", "working", meta, passive=True)
        elif any(v is not None and v < (27, 2, 0) for v in (os_t, sys_t)):
            checks.append(suite.row("security.stub_fw", "warn", "pre-27.2 firmware (%s)" % meta, cell="stub-272"))
            cells["stub-272"] = suite.cell("warn", "partial", meta, passive=True)
        elif os_fw or sys_fw:
            # Aura may not know the system build yet. A build hint cannot
            # substitute for either release label in the pass condition.
            unknown = [name for name, v in (("OS", os_t), ("system", sys_t)) if v is None]
            reason = "unconfirmed %s firmware version (%s)" % (" and ".join(unknown), meta)
            if sys_fw == "unknown" and fw.get("iboot1") == "mBoot-20457.61.4":
                reason += " - system build matches macOS 27.3 (26C60)"
            checks.append(suite.row("security.stub_fw", "warn", reason, cell="stub-272"))
            cells["stub-272"] = suite.cell("warn", "partial" if os_t or sys_t else "untested", reason, passive=True)
        else:
            checks.append(suite.row("security.stub_fw", "skip", "no os-fw/system-fw version properties in DT /chosen", cell="stub-272"))
            cells["stub-272"] = suite.cell("skip", "untested", "no stub firmware version in DT /chosen", passive=True)

    # 2. UEFI and lockdown can both be active with an unverified Stage 2 payload.
    sb = _efi_u8("SecureBoot")
    sm = _efi_u8("SetupMode")
    ld = _lockdown_mode()
    chain, _ = timed(_boot_chain, timeout)
    details["secure_boot"] = {"secure_boot": sb, "setup_mode": sm, "lockdown": ld, "chain": chain}
    summary = "UEFI SecureBoot=%s, SetupMode=%s, lockdown=%s" % (
        sb if sb is not None else "?", sm if sm is not None else "?", ld or "unknown")
    if chain:
        modes = ", ".join(stage + " " + chain["policies"].get(stage, "?")
                          for stage in ("stage1", "stage2", "u-boot"))
        summary += ", chain=%s (%s)" % (chain["state"] or "unknown", modes)
        if not chain["reports_enforcement"]:
            summary += ", enforcement unconfirmed"
    else:
        summary += ", Aurora chain unavailable"
    level = "skip" if sb is None and not chain else "warn"
    if (sb == 1 and sm == 0 and ld in ("integrity", "confidentiality")
            and chain and chain["reports_enforcement"]):
        level = "pass"
        summary += ", UKI identity and refusal tests pending"
    # A passive handoff report cannot qualify refusal of an unsigned boot.
    checks.append(suite.row("security.secure_boot", level, summary, cell="secure-boot"))
    state = "partial" if sb == 1 or chain else "untested"
    cells["secure-boot"] = suite.cell(level, state, summary, passive=True)

    # 3. Device Security (fwupd HSI)
    ds, dserr = timed(_device_security, min(timeout, 6.0), min(timeout, 5.0))
    if dserr or ds is None:
        why = "fwupdmgr/fwupdtool unavailable" if not dserr else ("fwupd probe " + dserr)
        checks.append(suite.row("security.device_security", "skip", why, cell="device-security"))
        cells["device-security"] = suite.cell("skip", "untested", why, passive=True)
    elif ds.get("error"):
        details["device_security"] = ds
        checks.append(suite.row("security.device_security", "skip", "%s: %s" % (ds["tool"], ds["error"]), cell="device-security"))
        cells["device-security"] = suite.cell("skip", "untested", "%s unavailable" % ds["tool"], passive=True)
    else:
        details["device_security"] = ds
        hsi = ds["hsi"]
        rating = hsi if hsi and not hsi.startswith("HSI:INVALID") else "no overall HSI rating reported"
        ds["failed_count"] = ds["attr_count"] - ds["passed_count"] - ds["missing_count"]
        summary = "fwupd reports %d/%d successful, %d unsuccessful, %d missing data (%s)" % (
            ds["passed_count"], ds["attr_count"], ds["failed_count"], ds["missing_count"], rating)
        if any(row["id"] == "org.fwupd.hsi.Mtd.Locked" and row["missing_data"]
               for row in ds["attributes"]):
            # The controller's software write guard cannot establish a hardware lock.
            guard = sysfs.read("/sys/module/spi_apple_qspi/parameters/read_only")
            if guard in ("Y", "1", "N", "0"):
                ds["qspi_read_only"] = guard in ("Y", "1")
                summary += ", QSPI driver read-only mode %s (hardware lock unknown)" % (
                    "on" if ds["qspi_read_only"] else "off")
        complete = ds["passed_count"] == ds["attr_count"] and "!" not in (hsi or "")
        level = "pass" if complete else "warn"
        checks.append(suite.row("security.device_security", level, summary, cell="device-security"))
        cells["device-security"] = suite.cell(level, "working" if complete else "partial", summary, passive=True)

    # 4. Boot attestation (TPM + measured event log)
    tpm, terr = timed(_tpm_attestation, timeout)
    if terr or tpm is None:
        checks.append(suite.row("security.boot_attestation", "skip", "TPM probe " + (terr or "failed"), cell="boot-attestation"))
        cells["boot-attestation"] = suite.cell("skip", "untested", "TPM probe failed", passive=True)
    else:
        details["boot_attestation"] = tpm
        if tpm["tpms"] and (tpm["event_log_bytes"] or 0) > 0:
            desc = "%s, measured log %d B" % (", ".join(tpm["tpms"]), tpm["event_log_bytes"])
            checks.append(suite.row("security.boot_attestation", "pass", desc + " (read-only)", cell="boot-attestation"))
            cells["boot-attestation"] = suite.cell("pass", "partial", desc + " (read-only)", passive=True)
        elif tpm["tpms"]:
            desc = "%s present, no binary_bios_measurements log" % ", ".join(tpm["tpms"])
            checks.append(suite.row("security.boot_attestation", "warn", desc, cell="boot-attestation"))
            cells["boot-attestation"] = suite.cell("warn", "partial", desc, passive=True)
        elif tpm["sep_attest_present"]:
            desc = "SEP attestation interface present, no TPM exposed, quote untested"
            checks.append(suite.row("security.boot_attestation", "skip", desc, cell="boot-attestation"))
            cells["boot-attestation"] = suite.cell("skip", "untested", desc, passive=True)
        else:
            checks.append(suite.row("security.boot_attestation", "skip", "no TPM device exposed for measured boot", cell="boot-attestation"))
            cells["boot-attestation"] = suite.cell("skip", "untested", "no TPM device exposed", passive=True)

    # 5. Hardware AES crypto engine (apple-aes / aes-apple-sio + ARMv8 aes-ce)
    aes, aerr = timed(_crypto_aes, timeout)
    if aerr or aes is None:
        checks.append(suite.row("security.crypto_aes", "warn", "/proc/crypto probe " + (aerr or "failed"), cell="crypto-aes"))
        cells["crypto-aes"] = suite.cell("warn", "partial", "/proc/crypto probe failed", passive=True)
    else:
        details["crypto_aes"] = aes
        app = aes["apple_aes_drivers"]
        ce = aes["arm_ce_drivers"]
        if app:
            desc = "%d Apple AES driver(s) (%s)" % (len(app), ", ".join(app[:4]))
            checks.append(suite.row("security.crypto_aes", "pass", desc, cell="crypto-aes"))
            cells["crypto-aes"] = suite.cell("pass", "working", ", ".join(app[:3]), passive=True)
        elif ce:
            desc = "ARMv8 AES-CE active (%s); no apple-aes SIO driver" % ", ".join(ce[:3])
            checks.append(suite.row("security.crypto_aes", "warn", desc, cell="crypto-aes"))
            cells["crypto-aes"] = suite.cell("warn", "partial", desc, passive=True)
        else:
            checks.append(suite.row("security.crypto_aes", "fail", "no hardware AES drivers in /proc/crypto", cell="crypto-aes"))
            cells["crypto-aes"] = suite.cell("fail", "broken", "no hardware AES drivers", passive=True)

    return {"checks": checks, "cells": cells, "details": details}
