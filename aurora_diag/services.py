# SPDX-License-Identifier: MIT
"""Userspace that the hardware depends on: is it installed, running, and
holding the state it needs.

Units are found by pattern in what systemd knows about (system units and,
for each logged-in desktop user, user units), so a renamed or new unit
still shows up. Touch ID state is read from files only (enrolled print
files and the SEP host state); nothing asks fprintd or the SEP anything.
"""

import glob
import configparser
import os
import pwd
import re
import shutil
import subprocess

from . import audio, sysfs

UNIT_RE = re.compile(r"^(aurora[-\w]*|speaker[-\w]*|fprintd|iio-sensor-proxy|power-profiles-daemon|tuned|tuned-ppd|"
                     r"thermald|upower|bluetooth|NetworkManager|wpa_supplicant|iwd|gdm|sddm|greetd|"
                     r"systemd-backlight@.*|alsa-state|alsa-restore|asahi[-\w]*|macsmc[-\w]*|"
                     r"pipewire|pipewire-pulse|wireplumber|shairport-sync|nqptp)\.(service|socket|timer)$")
USER_UNITS = ("pipewire.service", "pipewire-pulse.service", "wireplumber.service")
PROPERTIES = ("Id,ActiveState,SubState,UnitFileState,ExecMainStartTimestamp,NRestarts,Result,"
              "LoadState,Type,BusName,TriggeredBy")


def _run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""


GPU_READY = "aurora-gpu-ready.service"
DISPLAY_MANAGERS = ("display-manager.service", "greetd.service", "plasmalogin.service")


def gpu_ready(timeout=3):
    """One boot diagnostic. The helper deliberately exits zero on timeout."""
    props = ("Id,LoadState,UnitFileState,ActiveState,SubState,Result,Before,After,"
             "ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic")
    _, out = _run(["systemctl", "show", "--no-pager", "-p", props, GPU_READY, *DISPLAY_MANAGERS],
                  timeout=timeout)
    blocks = [dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
              for block in out.strip().split("\n\n") if block.strip()]
    u = blocks[0] if blocks else {}
    if u.get("Id") != GPU_READY:
        return "skip", "systemd status unavailable"
    load = u.get("LoadState")
    if load == "not-found":
        return "skip", "not installed"
    if load != "loaded":
        return "fail", "load state %s" % load

    active, result = u.get("ActiveState"), u.get("Result")
    parts = ["%s/%s, %s, %s" % (active, u.get("SubState"), u.get("UnitFileState"), result)]
    failed = active == "failed" or result not in (None, "", "success")
    # A display manager can pull in a disabled unit through a Wants= drop-in.
    warn = active != "active" or u.get("UnitFileState") in ("masked", "masked-runtime")

    # systemd resolves display-manager.service to the canonical unit name.
    # Direct display managers (plasmalogin.service, greetd.service) can run
    # without a display-manager.service alias.
    dms = blocks[1:]
    dm_alias = dms[0] if dms and dms[0].get("LoadState") == "loaded" else None
    active_dms = []
    seen_ids = set()
    if dm_alias is not None:
        active_dms.append(dm_alias)
        if dm_alias.get("Id"):
            seen_ids.add(dm_alias["Id"])
    for cand in dms[1:]:
        if cand.get("LoadState") != "loaded":
            continue
        cid = cand.get("Id")
        if cid and cid in seen_ids:
            continue
        c_start = cand.get("ExecMainStartTimestampMonotonic", "")
        started = c_start.isdigit() and int(c_start) > 0
        c_active = cand.get("ActiveState", "")
        c_enabled = cand.get("UnitFileState", "")
        if started or c_active not in ("", "inactive") or c_enabled in ("enabled", "enabled-runtime", "linked", "linked-runtime"):
            active_dms.append(cand)
            if cid:
                seen_ids.add(cid)

    before_units = set(u.get("Before", "").split())
    if active_dms:
        targets = set()
        if dm_alias is not None:
            targets.add("display-manager.service")
            if dm_alias.get("Id"):
                targets.add(dm_alias["Id"])
        for cand in active_dms:
            if cand is not dm_alias and cand.get("Id"):
                targets.add(cand["Id"])
        missing_dm = any(
            not (({"display-manager.service", cand.get("Id")} if cand is dm_alias else {cand.get("Id")}) & before_units)
            for cand in active_dms
        )
        before = sorted(targets.intersection(before_units))
    else:
        targets = set(DISPLAY_MANAGERS)
        before = sorted(targets.intersection(before_units))
        missing_dm = not before
    parts.append("before " + ", ".join(before) if before and not missing_dm else "missing display manager ordering")
    firmware = "aurora-vendor-firmware.service" in u.get("After", "").split()
    if not firmware:
        parts.append("missing After=aurora-vendor-firmware.service")
    warn = warn or missing_dm or not firmware

    start = u.get("ExecMainStartTimestampMonotonic", "")
    end = u.get("ExecMainExitTimestampMonotonic", "")
    if start.isdigit() and end.isdigit() and 0 < int(start) <= int(end):
        parts.append("%.3f s" % ((int(end) - int(start)) / 1e6))
        for cand in active_dms:
            dm_start = cand.get("ExecMainStartTimestampMonotonic", "")
            if dm_start.isdigit() and 0 < int(dm_start) < int(end):
                parts.append("display manager started before GPU wait finished")
                warn = True
                break
    rc, log = _run(["journalctl", "-b", "-u", GPU_READY, "--no-pager", "-q", "-o", "cat", "-n", "30"],
                   timeout=timeout)
    wait = re.search(r"^aurora-gpu-ready: timed out after ([0-9.]+)s waiting for Apple GPU render node", log, re.M)
    if wait:
        parts.insert(0, "render node timed out after %s s" % wait[1])
        warn = True
    elif rc != 0 or not log.strip():
        parts.append("journal unavailable")
    return ("fail" if failed else "warn" if warn else "pass"), "; ".join(parts)


def system_units():
    if not shutil.which("systemctl"):
        return []
    rc, out = _run(["systemctl", "list-unit-files", "--no-legend", "--no-pager", "--type=service,socket,timer"])
    names = [l.split()[0] for l in out.splitlines() if l.split() and UNIT_RE.match(l.split()[0])]
    names = [n for n in names if "@" not in n or not n.endswith("@.service")]
    res = []
    if not names:
        return res
    return _show_units(["systemctl"], names)


def _show_units(cmd, names, bus_names=None):
    rc, out = _run(cmd + ["show", "--no-pager", "-p", PROPERTIES] + names)
    res = []
    cur = {}
    for line in out.splitlines() + [""]:
        if not line.strip():
            if cur:
                res.append(cur)
            cur = {}
            continue
        k, _, v = line.partition("=")
        cur[k] = v
    # TriggeredBy may name a socket outside UNIT_RE. Read its state as well.
    sockets = sorted({n for u in res for n in u.get("TriggeredBy", "").split() if n.endswith(".socket")})
    active_sockets = set()
    if sockets:
        _, socket_out = _run(cmd + ["show", "--no-pager", "-p", "Id,ActiveState,LoadState"] + sockets)
        for block in socket_out.strip().split("\n\n"):
            props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if props.get("ActiveState") == "active" and props.get("LoadState") == "loaded":
                active_sockets.add(props.get("Id"))
    registered = _bus_names() if bus_names is None else bus_names
    return [{"unit": u.get("Id"), "active": u.get("ActiveState"), "sub": u.get("SubState"),
             "enabled": u.get("UnitFileState"), "since": u.get("ExecMainStartTimestamp") or None,
             "restarts": int(u["NRestarts"]) if u.get("NRestarts", "").isdigit() else None,
             "result": u.get("Result"), "load": u.get("LoadState"),
             "type": u.get("Type"), "bus_name": u.get("BusName") or None,
             "bus_activatable": u.get("Type") == "dbus" and u.get("BusName") in registered,
             "active_sockets": sorted(active_sockets.intersection(u.get("TriggeredBy", "").split()))}
            for u in res]


def _bus_names():
    """Read D-Bus activation registrations without starting a service."""
    names = set()
    for base in ("/etc", "/usr/local/share", "/usr/share"):
        directory = base + "/dbus-1/system-services"
        for name in sysfs.listdir(directory):
            if not name.endswith(".service"):
                continue
            parser = configparser.ConfigParser(interpolation=None)
            try:
                parser.read_string(sysfs.read(directory + "/" + name) or "")
                names.add(parser.get("D-BUS Service", "Name"))
            except configparser.Error:
                continue
    return names


def idle_activatable(unit):
    """An idle, successfully stopped unit with a usable activation source."""
    return (unit.get("active") == "inactive" and unit.get("load") == "loaded"
            and unit.get("enabled") not in ("masked", "masked-runtime")
            and unit.get("result") in ("success", None, "")
            and bool(unit.get("bus_activatable") or unit.get("active_sockets")))


def snapshot_idle(unit, state, details):
    if unit in details:
        return idle_activatable(dict(details[unit], active=state))
    # Old schema-1 files have no activation metadata. fprintd is a known
    # D-Bus-activated daemon; do not generalize this to arbitrary idle units.
    return unit == "fprintd.service" and state == "inactive"


def activation_details(unit):
    """Only activation facts belong in snapshots, not timestamps or counters."""
    return {k: unit.get(k) for k in ("load", "enabled", "result", "type", "bus_name",
                                    "bus_activatable", "active_sockets")}


def desktop_users():
    out = []
    for p in pwd.getpwall():
        if p.pw_uid >= 1000 and p.pw_uid < 60000 and os.path.isdir("/run/user/%d" % p.pw_uid):
            out.append(p)
    return out


def user_units():
    res = []
    if not shutil.which("systemctl"):
        return res
    for p in desktop_users():
        if os.geteuid() == 0:
            cmd = ["systemctl", "--user", "-M", "%s@" % p.pw_name]
        elif os.geteuid() == p.pw_uid:
            cmd = ["systemctl", "--user"]
        else:
            continue
        for u in _show_units(cmd, list(USER_UNITS), bus_names=set()):
            res.append(dict(u, user=p.pw_name))
    return res


def touchid():
    """Enrolment and SEP host-state files (root reads them; never opened
    beyond a stat)."""
    out = {"fprint_users": {}, "sep_state_files": []}
    for d in glob.glob(sysfs.root("/var/lib/fprint") + "/*"):
        user = os.path.basename(d)
        prints = [f for f in glob.glob(d + "/**/*", recursive=True) if os.path.isfile(f)]
        out["fprint_users"][user] = len(prints)
    if not os.access(sysfs.root("/var/lib/fprint"), os.R_OK | os.X_OK) and sysfs.exists("/var/lib/fprint"):
        out["fprint_users"] = "unreadable (needs root)"
    for f in sorted(glob.glob(sysfs.root("/var/lib") + "/aurora-sep*")):
        try:
            st = os.stat(f)
            out["sep_state_files"].append({"file": sysfs.unroot(f), "bytes": st.st_size, "mtime": int(st.st_mtime)})
        except OSError:
            pass
    out["sep_bio_node"] = sysfs.exists("/dev/sep-bio")
    pam = []
    for f in glob.glob(sysfs.root("/etc/pam.d") + "/*"):
        text = sysfs.read(sysfs.unroot(f)) or ""
        if "pam_fprintd" in text:
            pam.append(os.path.basename(f))
    out["pam_fprintd_in"] = sorted(pam)
    return out


def speakerguardd(rs=None):
    rs = rs if rs is not None else audio.speaker_protection()
    by = {r["id"]: r for r in rs}
    val = {id_: r["value"] for id_, r in by.items()}
    units = {key: by.get("speaker.%s.service" % unit, {}) for unit, (key, _) in audio.DAEMONS.items()}
    coils = {r["id"].replace("speaker.speakerguardd.", ""): r["value"] for r in rs
             if r["attr"] in ("t_coil_C", "t_magnet_C") and isinstance(r["value"], (int, float))}
    amps = [v for k, v in val.items() if k.startswith("speaker.speakerguardd-v2.session.") and k.endswith(".amps")]
    age = val.get("speaker.speakerguardd.age")
    return {**{key: r.get("value") for key, r in units.items()},
            "start": {key: r.get("label") for key, r in units.items()},
            "v2_steps": {s: val[id_] for s in audio.V2_STEPS if (id_ := "speaker.speakerguardd-v2." + s) in val},
            "v2_graph": val.get("speaker.speakerguardd-v2.graph.result"),
            "v2_graph_error": val.get("speaker.speakerguardd-v2.graph"),
            "v2_amps": amps[0] if amps else None,
            "armed": val.get("speaker.speakerguardd.armed"), "state_error": val.get("speaker.speakerguardd.state"),
            "state_age_s": age, "model_temperatures_C": coils,
            "hottest_coil_C": max((v for k, v in coils.items() if k.endswith(".t_coil_C")), default=None),
            # 0.1 and k114 write the model. The file stays when they stop.
            "model_live": bool(coils) and _fresh(age) and "active" in (
                val.get("speaker.speakerguardd.service"), val.get("speaker.speakerguardd-k114.service")),
            "has_speaker": audio.has_speaker()}


def _fresh(age):
    """Whether 0.1 still writes its state: twice a second, so 5 s are ten missed writes."""
    return age is not None and 0 <= age < 5


def _daemon_report(key, sg):
    """(whether it looks healthy, text): what a running daemon publishes about itself."""
    if key == "v2":
        return sg.get("v2_graph") in (None, "pass"), ", graph %s, amps %s" % (
            sg.get("v2_graph") or sg.get("v2_graph_error") or "not reported", sg.get("v2_amps") or "-")
    if key == "speakersafetyd":
        return True, ""
    age, coil, error = sg.get("state_age_s"), sg.get("hottest_coil_C"), sg.get("state_error")
    if age is None or coil is None and not error:
        return False, ", state not reported"
    if not _fresh(age):
        return False, ", state %.0f s old" % age
    return True, ", state " + error if error else ", armed %s, hottest coil %.1f C" % (sg.get("armed"), coil)


def speaker_verdict(sg):
    """(level, text) for what protects the speakers; "off" when there are none.
    Every command uses this one.

    A daemon that runs may have lifted the kernel's own limit. So say that the
    limit holds only when every daemon is known to be stopped, and "ok" only for
    one daemon that is known to run."""
    held, why = ": the kernel's own limit holds the speakers", " (`journalctl -b -u 'speaker*'` says why)"
    states = {key: sg.get(key) or "unknown" for key, _ in audio.DAEMONS.values()}
    active = [key for key, state in states.items() if state == "active"]
    steps = ["speakerguardd-v2-%s failed" % s for s, state in (sg.get("v2_steps") or {}).items() if state == "failed"]
    failed = steps or "failed" in states.values()
    said = ", ".join(["%s %s%s" % (name, states[key], _daemon_report(key, sg)[1] if key in active else "")
                      for key, name in audio.DAEMONS.values() if states[key] != "inactive"] + steps)
    if len(active) > 1:
        return "fail", said + ": only one of them can hold the speakers"
    if failed and not active:
        if set(states.values()) == {"inactive"}:
            said += ", and speakerguardd v2 requires it" + held + why
        return "fail", said
    if not set(states.values()) <= {"active", "inactive", "failed"}:
        return "warn", said
    if active:
        # v2 replaces the others, so their failure is history beside it.
        good = _daemon_report(active[0], sg)[0] and not (steps if active == ["v2"] else failed)
        return "ok" if good else "warn", said
    if not sg.get("has_speaker", True):
        return "off", "the kernel drives no internal speaker, no speaker protection daemon runs"

    how = {name: (sg.get("start") or {}).get(key) or "unknown" for key, name in audio.DAEMONS.values()}
    how = {name: start for name, start in how.items() if start != "not installed"}
    if not how:
        return "fail", "no speaker protection daemon is installed" + held
    text = "no speaker protection daemon runs (%s)%s" % (", ".join("%s %s" % s for s in how.items()), held)
    if set(how.values()) - {"disabled", "masked"}:  # those two are somebody's choice
        text += why
    return "fail" if {"bad-setting", "error"} & set(how.values()) else "warn", text


def all_services():
    return {"system": system_units(), "user": user_units(), "touchid": touchid(), "speakerguardd": speakerguardd()}


def _level(active):
    return {"active": "ok", "activating": "warn", "reloading": "warn", "failed": "fail"}.get(active, "off")


def readings():
    out = []
    for u in system_units():
        lvl = _level(u["active"])
        out.append({"id": "service.%s" % u["unit"], "cat": "service", "dev": u["unit"], "attr": "active",
                    "label": "%s/%s, %s%s" % (u["active"], u["sub"], u["enabled"],
                                               (", %d restarts" % u["restarts"]) if u.get("restarts") else ""),
                    "value": lvl if lvl != "off" else u["active"], "unit": None, "raw": u["active"], "path": None,
                    "writable": False})
    for u in user_units():
        out.append({"id": "service.user.%s.%s" % (u["user"], u["unit"]), "cat": "service", "dev": u["unit"],
                    "attr": "active", "label": "user %s" % u["user"], "value": u["active"], "unit": None,
                    "raw": u["active"], "path": None, "writable": False})
    t = touchid()
    fu = t["fprint_users"]
    out.append({"id": "service.touchid.enrolled", "cat": "service", "dev": "touchid", "attr": "enrolled",
                "label": "print files per user in /var/lib/fprint", "value": fu if isinstance(fu, str) else (fu or "none"),
                "unit": None, "raw": str(fu), "path": "/var/lib/fprint", "writable": False})
    out.append({"id": "service.touchid.sep_state", "cat": "service", "dev": "touchid", "attr": "sep_state",
                "label": "aurora SEP host state files", "value": len(t["sep_state_files"]), "unit": "files",
                "raw": str(len(t["sep_state_files"])), "path": "/var/lib", "writable": False})
    out.append({"id": "service.touchid.pam", "cat": "service", "dev": "touchid", "attr": "pam",
                "label": "PAM stacks using pam_fprintd", "value": ",".join(t["pam_fprintd_in"]) or "none",
                "unit": None, "raw": "", "path": "/etc/pam.d", "writable": False})
    return out
