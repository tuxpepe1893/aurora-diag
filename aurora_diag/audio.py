# SPDX-License-Identifier: MIT
"""Audio and speaker protection: READ ONLY for protection, by construction.

This module only ever reads speakerguardd's and speakersafetyd's published
state and the ALSA control values. It never opens a PCM, so it cannot play
or capture audio. Writes to mixer controls go through control.py, whose
policy refuses every control that belongs to speaker protection (see
SPEAKER_PROTECTED there).
"""

import glob
import math
import re
import shutil
import subprocess

from . import sysfs

# The units that can hold the speakers: {unit: (key in services.speakerguardd(),
# name in texts)}. speakerguardd-k114 is 0.1 packaged for one Mac.
DAEMONS = {"speakerguardd-v2": ("v2", "speakerguardd v2"), "speakersafetyd": ("speakersafetyd", "speakersafetyd"),
           "speakerguardd": ("service", "speakerguardd 0.1"), "speakerguardd-k114": ("k114", "speakerguardd-k114")}
# speakerguardd-v2 requires these units. When one of them fails, systemd drops
# that start of v2, and v2 itself only reads "inactive".
V2_STEPS = ("provision", "selfcheck", "switchtest")
# speakerguardd 0.1 rewrites this file twice a second from the moment it has the
# card, also when nothing plays, and leaves it there when it stops: "name value" lines, a "# speaker name ..." line with the fields of the
# model, then one "speaker" line for each speaker.
SG_STATE = "/run/speakerguardd/state"
# speakerguardd v2 publishes the graph it installed (key=value lines) and one
# session file per seat user (space separated key=value pairs).
SGV2_GRAPH = "/run/speakerguardd-graph/state"
SGV2_SESSIONS = "/run/speakerguardd/*/helper/session"


def parse_kv(text, sep=None):
    """key=value pairs, one per line (sep None) or split on sep."""
    out = {}
    for tok in (text or "").split(sep) if sep else (text or "").splitlines():
        k, eq, v = tok.strip().partition("=")
        if eq and k:
            out[k] = v
    return out


def _number(text):
    """The number in text. The text itself for nan and inf, which JSON cannot hold."""
    for kind in (int, float):
        try:
            v = kind(text)
            if math.isfinite(v):
                return v
        except (ValueError, OverflowError):
            pass
    return text


def _daemon_units():
    """{unit: (its state, whether systemd would start it)} for the daemons and
    for what v2 requires, without what systemctl cannot say."""
    if not shutil.which("systemctl"):
        return {}
    names = [d + ".service" for d in DAEMONS] + ["speakerguardd-v2-%s.service" % s for s in V2_STEPS]
    try:
        r = subprocess.run(["systemctl", "show", "--no-pager", "-p", "Id,LoadState,ActiveState,Result,WantedBy"] + names,
                           capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    units = {}
    for u in (parse_kv(block) for block in r.stdout.split("\n\n")):
        start = u.get("LoadState")
        if start == "not-found":
            start = "not installed"
        elif start == "loaded":
            # Not UnitFileState: Arch starts v2 through a link in /usr/lib, and
            # systemd calls such a unit "disabled".
            start = ("skipped by its condition" if u.get("Result") == "exec-condition" else
                     "enabled" if u.get("WantedBy") else "disabled")
        units[u.get("Id", "").removesuffix(".service")] = u.get("ActiveState"), start
    return units


def has_speaker():
    """Whether the kernel drives an internal speaker, or its device tree says so.
    The Mac mini J773s has one whose sound card is disabled there."""
    for p in (sysfs.read("/proc/asound/pcm") or "").splitlines():
        if re.search(r"\b(speakers?|tas\d+|sn012776|ssm\d+|macaudio)\b", p, re.I) and "playback" in p.lower():
            return True
    for base in ("/sys/firmware/devicetree/base", "/proc/device-tree"):
        for entry in sysfs.listdir(base):
            if entry == "sound" or entry.startswith("sound@"):
                node = base + "/" + entry
                if ("apple,macaudio" in sysfs.dt_strings(node + "/compatible")
                        and sysfs.dt_strings(node + "/status") in ([], ["okay"], ["ok"])):
                    return True
    return False


def speaker_protection():
    """Readings for the daemons that can hold the speakers. Unreadable state
    (not root) is reported as such, never guessed."""
    out = []

    def rd(id_, attr, value, unit=None, label=None, path=None):
        out.append({"id": id_, "cat": "speaker", "dev": id_.split(".")[1], "attr": attr,
                    "label": label, "value": value, "unit": unit, "raw": str(value),
                    "path": path, "writable": False})

    units = _daemon_units()
    for d in DAEMONS:
        state, start = units.get(d, (None, None))
        rd("speaker.%s.service" % d, "service", state or "unknown", label=start)
    for step in V2_STEPS:
        state, start = units.get("speakerguardd-v2-" + step, (None, "not installed"))
        # A failed one still counts after its file is gone, as long as v2 is there.
        if start != "not installed" or state == "failed" and units.get("speakerguardd-v2") != ("inactive", "not installed"):
            rd("speaker.speakerguardd-v2.%s" % step, step, state)

    if sysfs.exists(SGV2_GRAPH):
        text = sysfs.read(SGV2_GRAPH)
        if text is None:
            rd("speaker.speakerguardd-v2.graph", "graph", "unreadable (needs root)", path=SGV2_GRAPH)
        else:
            for k, v in parse_kv(text).items():
                if k != "user":
                    rd("speaker.speakerguardd-v2.graph.%s" % k, k, v, path=SGV2_GRAPH)
    for f in sorted(glob.glob(sysfs.root(SGV2_SESSIONS))):
        path = sysfs.unroot(f)
        uid = path.split("/")[3]
        text = sysfs.read(path)
        if text is None:
            rd("speaker.speakerguardd-v2.session.%s" % uid, "session", "unreadable (needs root)", path=path)
            continue
        for k, v in parse_kv(text, sep=" ").items():
            if k in ("links", "carrier", "amps", "wiring"):
                rd("speaker.speakerguardd-v2.session.%s.%s" % (uid, k), k, v, path=path)

    age = sysfs.age(SG_STATE)
    if age is not None:
        rd("speaker.speakerguardd.age", "age", round(age, 1), "s", path=SG_STATE)
        text = sysfs.read(SG_STATE)
        if text is None:
            rd("speaker.speakerguardd.state", "state", "unreadable (needs root)", path=SG_STATE)
        fields = []
        for f in map(str.split, (text or "").splitlines()):
            if f[:2] == ["#", "speaker"]:
                fields = f[3:]
            elif len(f) == 2 and f[0] not in ("age", "service", "state"):  # those are the tool's own
                rd("speaker.speakerguardd.%s" % f[0], f[0], _number(f[1]), path=SG_STATE)
            elif f[:1] == ["speaker"] and len(f) == len(fields) + 2:
                for k, v in zip(fields, f[2:]):
                    unit = k.rpartition("_")[2]
                    rd("speaker.speakerguardd.speaker.%s.%s" % (f[1], k), k, _number(v),
                       unit if unit in ("C", "W", "V", "dB") else None, "speaker " + f[1], SG_STATE)

    # speakersafetyd keeps no live state file; its blackbox dumps show faults.
    bb = "/var/lib/speakersafetyd/blackbox"
    if sysfs.isdir(bb):
        rd("speaker.speakersafetyd.blackbox_dumps", "blackbox_dumps", len(sysfs.listdir(bb)), path=bb)
    return out


def alsa_controls():
    """ALSA cards and every control value (amixer, read only)."""
    out = []
    ids = {}
    for c in sysfs.listdir("/proc/asound"):
        if re.fullmatch(r"card\d+", c):
            ids[c[4:]] = sysfs.read("/proc/asound/%s/id" % c) or c
    for num, cid in sorted(ids.items(), key=lambda kv: int(kv[0])):
        out.append({"id": "alsa.%s.card" % cid, "cat": "audio", "dev": cid, "attr": "card",
                    "label": None, "value": num, "unit": None, "raw": num,
                    "path": "/proc/asound/card%s" % num, "writable": False})
        if not shutil.which("amixer"):
            continue
        try:
            r = subprocess.run(["amixer", "-c", num, "contents"], capture_output=True,
                               text=True, errors="replace", timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode != 0:
            continue
        cur = None
        for line in r.stdout.splitlines():
            m = re.match(r"numid=(\d+),iface=(\w+),name='(.*)'", line)
            if m:
                cur = {"numid": m.group(1), "iface": m.group(2), "name": m.group(3)}
                continue
            if cur and line.strip().startswith(": values="):
                val = line.split("=", 1)[1]
                out.append({"id": "alsa.%s.%s" % (cid, cur["name"].replace(" ", "_")), "cat": "audio",
                            "dev": cid, "attr": cur["name"], "label": "numid=%s %s" % (cur["numid"], cur["iface"]),
                            "value": val, "unit": None, "raw": val, "path": "alsa:%s:%s" % (num, cur["numid"]),
                            "writable": True})
                cur = None
    return out
