# SPDX-License-Identifier: MIT
"""The data behind the dashboard, as one JSON-able dict.

The Textual UI only renders what collect() returns, so the same screen can
show this machine live or a capture from another one (`tui --dump FILE`
on the machine, `tui --snapshot FILE` anywhere). Fast parts are collected
every second, slow parts (subsystems, services, clocks, GPU APIs) less
often.
"""

import json
import os
import re
import time

from . import ane, audio, check, clocks, comparison, fans, gpu, haptics, log, privacy, sections, services, sources, subsystems
from .probe import timed

SCHEMA = "aurora-diag/dashboard"


def fast(m, slow=None):
    rs = sources.collect(list(sources.FAST_SOURCES), [audio.speaker_protection])
    sp = [r for r in rs if r["cat"] == "speaker"]
    secs = {}
    for name, fn in (("thermal", lambda: sections.thermal(rs)), ("cpu", sections.cpu),
                     ("gpu", lambda: sections.gpu(slow)), ("memory", sections.memory),
                     ("power", lambda: sections.power(rs)), ("audio", lambda: sections.audio_section(sp)),
                     ("sensors", lambda: sections.sensors(rs))):
        v, err = timed(fn, 5)
        secs[name] = v if err is None else sections.section(name, name.title(), [sections.item(name, "warn", "probe failed: " + err)],
                                                            headline="probe failed", level="warn")
    return {"t": time.time(), "readings": rs, "fans": fans.fans(), "hottest": fans.hottest(), "sections": secs}


def slow(m, api=True):
    out = {"t": time.time()}
    for key, fn, to in (("subsystems", subsystems.subsystems, 10), ("services", services.all_services, 10),
                        ("clocks", clocks.all_clocks, 10), ("haptics", lambda: haptics.status(m), 5),
                        ("ane", ane.collect, 8),
                        ("gpu_devices", lambda: [dict(d, name=n) for n, d in gpu.gpu_names()], 5),
                        ("gpu_clients", gpu.per_process, 5)):
        v, err = timed(fn, to)
        out[key] = v if err is None else {"error": err}
    v, err = timed(lambda: comparison.build(m.as_dict(), sources.collect(["hwmon"]),
                                           out.get("clocks") or {}, out.get("ane") or {}), 8)
    out["comparison"] = v if err is None else {"error": err}
    from . import demos
    v, err = timed(demos.inventory, 15)
    out["demos"] = v if err is None else {"error": err}
    subs = out["subsystems"] if isinstance(out["subsystems"], list) else None
    secs = sections.collect([n for n in sections.ORDER if n != "health"], subs=subs)
    v, err = timed(lambda: check.run(m, api=False, secs=secs), 20)
    out["check"] = v if err is None else {"error": err}
    if err is None:
        secs["health"] = sections.health(check_result=v)
    out["sections"] = secs
    if api:
        vk, err = timed(gpu.vulkan, 60)
        gl, err2 = timed(gpu.gl, 60, False)
        out["vulkan"] = vk if not err else {"error": err}
        out["gl"] = gl if not err2 else {"error": err2}
        try:
            from . import compliance
            out["compliance"] = compliance.summary(out["vulkan"], out["gl"])
        except Exception as e:
            out["compliance"] = {"error": repr(e)}
    return out


def log_tail(n=200):
    try:
        with open(log.log_path()) as f:
            return f.readlines()[-n:]
    except OSError:
        return []


def collect(m, api=True):
    d = {"schema": SCHEMA, "version": 1, "host": os.uname().nodename, "kernel": os.uname().release,
         "machine": m.as_dict()}
    d["slow"] = slow(m, api)
    sections.cpu()   # prime the CPU deltas so the first live sample is a real one
    time.sleep(0.5)
    d.update(fast(m, d["slow"]))
    d["log"] = log_tail()
    return d


def dump(m, path):
    d = collect(m)
    # A few fast samples so the sparklines have something to show.
    hist = []
    for _ in range(20):
        hist.append(fast(m, d["slow"]))
        time.sleep(0.5)
    d["history"] = [{"t": h["t"], "values": dict({r["id"]: r["value"] for r in h["readings"]
                                                  if isinstance(r["value"], (int, float))},
                                                 **{"section." + n: s.get("spark") for n, s in h["sections"].items()
                                                    if isinstance(s.get("spark"), (int, float))})} for h in hist]
    d.update({k: hist[-1][k] for k in ("readings", "fans", "hottest", "sections", "t")})
    d["sections"] = dict(d["slow"].get("sections") or {}, **hist[-1]["sections"])
    # Two seconds of motion at 20 Hz, so a capture can replay the motion demo.
    from . import demos
    if any(x["name"] == "motion" and x["level"] in ("ok", "warn") for x in d["slow"].get("demos") or [] if isinstance(x, dict)):
        ms = []
        for _ in range(60):
            ms.append(demos.motion_sample())
            time.sleep(0.05)
        d["motion_samples"] = ms
    if any(x["name"] == "whitepoint" and x["level"] == "ok" for x in d["slow"].get("demos") or [] if isinstance(x, dict)):
        ws = []
        for _ in range(8):
            ws.append(demos.whitepoint_sample())
            time.sleep(0.5)
        d["whitepoint_samples"] = ws
    with open(path, "w") as f:
        json.dump(d, f, default=str)
    return path


MAC = re.compile(r"\b[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}\b")
HOME = re.compile(r"(?<=/home/)[^/\s:]+")   # somebody's folder, whatever its name
# Never personal, even on a Mac called "gpu" or "mini": what the dashboard
# picks its rows by, and the model and board in the device tree.
KEEP = ("attr", "cat", "kind", "level", "machine")


def _record(line):
    """The object in a log line, or the line as it is if it holds none."""
    try:
        r = json.loads(line)
    except (TypeError, ValueError):
        return line
    return r if isinstance(r, dict) else line


def redact(d, host=None):
    """A copy of a capture safe to publish: Wi-Fi network names, MAC and
    Bluetooth addresses, login names and the host name replaced, the host
    name by `host` or else by "<host>", as in a report. Screenshots use it."""
    # In the JSON text of a log line an escape can hide a name: the n of \n
    # joins the word after it, and \" stands for a quote in a network name.
    d = dict(d, log=[_record(line) for line in d.get("log") or []])
    ssids, users = set(), set()

    def find(o):
        if isinstance(o, dict):
            if str(o.get("title") or "").startswith("Wi-Fi") and isinstance(o.get("rows"), list):
                for r in o["rows"]:
                    if len(r) >= 2 and r[0] == "SSID" and isinstance(r[1], str) and r[1] != "not connected":
                        ssids.add(r[1])
            # Who runs a user unit or a demo, and whose fingerprints are enrolled.
            if isinstance(o.get("user"), str):
                users.add(o["user"])
            if isinstance(o.get("fprint_users"), dict):
                users.update(o["fprint_users"])
            for v in o.values():
                find(v)
        elif isinstance(o, list):
            for v in o:
                find(v)
        elif isinstance(o, str):
            users.update(HOME.findall(o))
    find(d)
    # The Radio tile holds a long name cut to TILE_SSID characters.
    names = ssids | {s[:sections.TILE_SSID] for s in ssids}
    host = host or "<host>"
    # The host name now and when each log line was written, full and short.
    # Also in lower case: Fedora's installer names an LVM volume group that way.
    hosts = {r["host"] for r in [d] + d["log"] if isinstance(r, dict) and isinstance(r.get("host"), str)}
    hosts |= {h.split(".")[0] for h in hosts}
    hosts |= {h.lower() for h in hosts}
    # As in a report, a distribution's default name stays: "aurora" is also in
    # the kernel release. "user" is a word in the tool's own texts.
    words = [w for w, _ in privacy.Redactor(names=users - {"aurora", "user"}, hosts=hosts).words]
    # All in one pass, the longest first, so that none is broken up by another
    # one inside it: the host "alice-home" on the network "home", or a host
    # "aa" in a MAC address (17 characters).
    parts = [(17, MAC.pattern)] + [(len(n), re.escape(n)) for n in names if n]
    # Whole words only: "arch" is also in aarch64. LVM doubles each hyphen.
    parts += [(len(w), r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(w).replace(r"\-", "--?")) for w in words]
    rx = re.compile("|".join([HOME.pattern] + [p for _, p in sorted(parts, reverse=True)]))

    def shown(m):
        return ("<wifi>" if m[0] in names else "xx:xx:xx:xx:xx:xx" if MAC.fullmatch(m[0]) else
                "<user>" if m[0] in users else host)

    def clean(o):
        if isinstance(o, str):
            return rx.sub(shown, o)
        if isinstance(o, dict):
            o = {k: v if k in KEEP else clean(v) for k, v in o.items()}
            # By itself a login name always goes, also "user" or a single letter.
            if isinstance(o.get("user"), str):
                o["user"] = "<user>"
            if isinstance(o.get("fprint_users"), dict):
                prints = o["fprint_users"].values()   # the names are the keys: number them, or two would become one
                o["fprint_users"] = {"<user>" if i == 1 else "<user %d>" % i: n for i, n in enumerate(prints, 1)}
            return o
        if isinstance(o, list):
            return [clean(v) for v in o]
        return o
    d = dict(clean(d), host=host)
    d["log"] = [json.dumps(r, separators=(",", ":")) if isinstance(r, dict) else r for r in d["log"]]
    return d


def load(path):
    with open(path) as f:
        d = json.load(f)
    if d.get("schema") != SCHEMA:
        raise ValueError("%s is not a dashboard capture (make one with `aurora-diag tui --dump FILE`)" % path)
    return d
