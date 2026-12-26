# SPDX-License-Identifier: MIT
"""Observe a desktop user's chosen application without logging its command or paths."""

import glob
import os
import re
import time

from . import gates, sysfs
from .probe import timed


def _process(pid):
    base = "/proc/%d" % pid
    stat = (sysfs.read(base + "/stat") or "").rpartition(") ")[2].split()
    if len(stat) < 20 or stat[0] in ("Z", "X"):
        return None
    # Fields 14/15 and 22, after removing pid and the parenthesized comm.
    return int(stat[19]), int(stat[11]) + int(stat[12])


def _mount_devices():
    # On Btrfs, stat reports the subvolume device, but maps uses the mount device.
    devices = {}
    for line in (sysfs.read("/proc/self/mountinfo", limit=1024 * 1024) or "").splitlines():
        fields = line.split(None, 3)
        if len(fields) == 4 and re.fullmatch(r"\d+:\d+", fields[2]):
            major, minor = fields[2].split(":")
            devices[fields[0]] = "%02x:%02x" % (int(major), int(minor))
    return devices


def _library_name(name, stem):
    return name.startswith(stem) and re.fullmatch(r"(?:-[\w.+-]+)?\.so(?:\.\d+)*", name[len(stem):])


def _host_files(stem, devices):
    files = set()
    for directory in ("/usr/lib", "/usr/lib64", "/usr/lib/aarch64-linux-gnu", "/run/opengl-driver/lib"):
        for path in glob.glob(sysfs.root(directory + "/" + stem + "*.so*")):
            if not _library_name(os.path.basename(path), stem):
                continue
            try:
                fd = os.open(path, os.O_PATH)
            except OSError:
                continue
            try:
                info = sysfs.read("/proc/self/fdinfo/%d" % fd) or ""
            finally:
                os.close(fd)
            fields = dict(re.findall(r"^(mnt_id|ino):\s*(\d+)$", info, re.M))
            device = devices.get(fields.get("mnt_id"))
            if device and "ino" in fields:
                files.add((device, fields["ino"]))
    return files


def _mesa_mappings(maps):
    """Compare file identities, not paths: a sandbox can have its own /usr/lib."""
    libraries = {"gallium": "libgallium", "egl": "libEGL_mesa", "glx": "libGLX_mesa", "gbm": "libgbm"}
    mapped = {}
    for line in maps.splitlines():
        fields = line.split(None, 5)
        if len(fields) != 6 or fields[4] == "0":
            continue
        name = os.path.basename(fields[5].removesuffix(" (deleted)"))
        for key, stem in libraries.items():
            if _library_name(name, stem):
                mapped.setdefault(key, set()).add((fields[3], fields[4]))

    devices = _mount_devices()
    result = {}
    for key, files in mapped.items():
        host = _host_files(libraries[key], devices)
        result[key] = "unknown" if not host else "host" if files <= host else "different"
    return result


def _evidence(pid, mesa=False):
    if os.stat(sysfs.root("/proc/%d" % pid)).st_uid != os.geteuid():
        return {}
    start = _process(pid)
    if not start:
        return {}
    limit = 8 * 1024 * 1024
    if mesa:
        # Check the byte limit before decoding: a truncated list can hide a second copy.
        with open(sysfs.root("/proc/%d/maps" % pid), "rb") as stream:
            data = stream.read(limit + 1)
        if not data or len(data) > limit:
            return {}
        libraries = _mesa_mappings(data.decode("utf-8", "replace"))
        end = _process(pid)
        return {"mesa": libraries} if end and start[0] == end[0] else {}
    maps = (sysfs.read("/proc/%d/maps" % pid, limit=limit) or "").lower()
    evidence = {
        "browser": bool(re.search(r"/(libxul\.so|chrome|chromium|firefox)(?:\s|$)", maps)),
        "steam": bool(re.search(r"/(steam|steamwebhelper|steamclient\.so)(?:\s|$)", maps)),
        "wine": "/ntdll.dll" in maps or "/ntdll.so" in maps,
        "proton": bool(re.search(r"/(?:proton[^/]*|[^/]+-proton[^/]*)/", maps)),
        "graphics": any(x in maps for x in ("/d3d12.dll", "/d3d11.dll", "/d3d9.dll", "/vulkan-1.dll")),
        "vulkan": "libvulkan" in maps or "winevulkan" in maps,
        "translation": any(x in maps for x in ("libfex", "/fexloader", "/fexinterpreter", "/box64")),
    }
    time.sleep(1)
    end = _process(pid)
    if not end or start[0] != end[0]:
        return {}
    evidence["cpu_ticks"] = end[1] - start[1]
    return evidence


def gate_session(machine, kind, pid, redactor=None):
    t0 = time.monotonic()
    flags = set()
    for line in (sysfs.read("/proc/cpuinfo") or "").splitlines():
        if line.partition(":")[0].strip() == "Features":
            flags.update(line.partition(":")[2].split())
    details = {"kind": kind, "sme": "sme" in flags, "sve": "sve" in flags, "features_known": bool(flags)}
    checks = []
    if os.geteuid() == 0 or pid < 1:
        checks.append(gates._row("session.process", "fail", "run as desktop user with a positive PID"))
    else:
        state, error = timed(_evidence, 5, pid, kind == "mesa")
        if error or not state:
            checks.append(gates._row("session.process", "fail", "process absent, changed or inaccessible"))
        elif kind == "mesa":
            details["observed"] = state
            if not state["mesa"]:
                checks.append(gates._row("session.mesa", "warn", "no supported Mesa mappings observed"))
            reasons = {"host": "matches host library", "different": "differs from host; retest with system libraries",
                       "unknown": "no host library found for comparison"}
            for key, status in sorted(state["mesa"].items()):
                checks.append(gates._row("session.mesa." + key, "pass" if status == "host" else "warn", reasons[status]))
        else:
            details["observed"] = state
            required = ("wine", "proton", "graphics", "vulkan") if kind == "proton" else (kind,)
            for key in required:
                checks.append(gates._row("session." + key, "pass" if state[key] else "fail",
                                         "mapped" if state[key] else "mapping not observed"))
            checks.append(gates._row("session.activity", "pass" if state["cpu_ticks"] > 0 else "warn",
                                     "%d CPU ticks in 1s" % state["cpu_ticks"]))
    return gates._finalize("session", machine, checks, details, time.monotonic() - t0, redactor=redactor)
