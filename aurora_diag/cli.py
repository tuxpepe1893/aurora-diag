# SPDX-License-Identifier: MIT
"""aurora-diag: one-stop bring-up diagnostics for Aurora machines.

Development and experimental use only. Reads need no privileges (some
sources, such as debugfs and speakerguardd's state, need root); changes
need root and are always journalled and reversible.
"""

import argparse
import json
import os
import re
import signal
import sys
import time

from . import __version__, audio, control, display, fans, haptics, log, sources, sysfs
from .machine import Machine


def all_readings(args, names=None):
    """Readings from the named sources ('audio' covers speaker protection and
    ALSA); None means every source."""
    names = list(names) if names else list(sources.SOURCES) + ["audio"]
    if getattr(args, "all_params", False):
        sources.SOURCES["modparam"] = lambda: sources.modparams(all_modules=True)
    src = [n for n in names if n in sources.SOURCES]
    extra = [audio.speaker_protection, audio.alsa_controls] if ("audio" in names or "speaker" in names) else []
    return sources.collect(src, extra)


def filtered(readings, args):
    cats = set(args.cat or [])
    rx = re.compile(args.grep, re.I) if getattr(args, "grep", None) else None
    out = []
    for r in readings:
        if cats and r["cat"] not in cats:
            continue
        if rx and not rx.search("%s %s %s" % (r["id"], r.get("label") or "", r.get("dev") or "")):
            continue
        out.append(r)
    return out


def fmt_value(r):
    v = r["value"]
    if isinstance(v, float):
        v = ("%.3f" % v).rstrip("0").rstrip(".")
    v = str(v)
    if "\n" in v:
        v = v.splitlines()[0] + " ..."
    if len(v) > 60:
        v = v[:57] + "..."
    return v + ((" " + r["unit"]) if r.get("unit") else "")


def print_table(readings):
    w = max([len(r["id"]) for r in readings] + [10])
    w = min(w, 70)
    for r in readings:
        lab = r.get("label") or ""
        flag = "w" if r.get("writable") else " "
        print("%-*s %s %-24s %s" % (w, r["id"][:w], flag, fmt_value(r), lab))


def emit_readings(args, readings, event="reading"):
    for r in readings:
        rec = {k: r[k] for k in ("id", "cat", "value", "unit", "label", "path", "writable")}
        if isinstance(rec["value"], str) and len(rec["value"]) > 4096:
            rec["value"] = rec["value"][:4096]
        log.event(event, **rec)
    if not args.json:
        print_table(readings)


# -- summary ----------------------------------------------------------------

def summary(readings, machine):
    by = {r["id"]: r for r in readings}
    out = {"machine": machine.as_dict()}
    lid = [r for r in readings if r["cat"] == "iio" and r.get("unit") == "deg"]
    if lid:
        out["lid_angle_deg"] = lid[0]["value"]
    als = [r for r in readings if r["cat"] == "iio" and r.get("unit") == "lux"]
    if als:
        out["ambient_lux"] = als[0]["value"]
    name, t = fans.hottest()
    if t is not None:
        out["hottest_die"] = {"sensor": name, "C": t}
    temps = [r for r in readings if r["cat"] == "temp" and r["attr"].endswith("_input") and isinstance(r["value"], (int, float))]
    out["temperatures"] = {"%s %s" % (r["dev"], r.get("label") or r["attr"]): r["value"] for r in temps}
    out["thermal_zones"] = {r["label"]: r["value"] for r in readings if r["cat"] == "thermal" and r["attr"] == "temp"}
    fl = fans.fans()
    out["fans"] = fl if fl else "none (fanless)"
    bat = {r["attr"]: r["value"] for r in readings if r["cat"] == "battery" and r["attr"] in ("capacity", "status", "power_now", "temp", "voltage_now")}
    if bat:
        out["battery"] = bat
    pw = {r.get("label") or "%s %s" % (r["dev"], r["attr"]): r["value"] for r in readings if r["cat"] == "power" and r["attr"].startswith("power") and r["attr"].endswith("_input")}
    if pw:
        out["power_W"] = pw
    out["cpufreq_MHz"] = {r["dev"]: r["value"] for r in readings if r["cat"] == "cpufreq" and r["attr"] == "scaling_cur_freq"}
    bl = [r for r in readings if r["cat"] == "backlight" and r["attr"] == "brightness"]
    if bl:
        out["backlight"] = bl[0]["value"]
    sg = [r for r in readings if r["cat"] == "speaker"]
    if sg:
        coils = [r["value"] for r in sg if r["attr"] == "t_coil_C" and isinstance(r["value"], (int, float))]
        out["speaker_protection"] = {
            "speakerguardd_v2": by.get("speaker.speakerguardd-v2.service", {}).get("value"),
            "speakerguardd_v2_graph": by.get("speaker.speakerguardd-v2.graph.result", {}).get("value"),
            "speakerguardd": by.get("speaker.speakerguardd.service", {}).get("value"),
            "speakerguardd_k114": by.get("speaker.speakerguardd-k114.service", {}).get("value"),
            "speakersafetyd": by.get("speaker.speakersafetyd.service", {}).get("value"),
            "armed": by.get("speaker.speakerguardd.armed", {}).get("value"),
            "hottest_coil_C": max(coils) if coils else None,
        }
    return out


# -- commands ---------------------------------------------------------------

def cmd_machine(args, m):
    d = m.as_dict()
    d["haptics"] = haptics.status(m).get("supported")
    d["fans"] = len(fans.fans())
    d["root"] = os.geteuid() == 0
    log.event("machine", **d)
    if not args.json:
        for k, v in d.items():
            print("%-12s %s" % (k, v))


def cmd_sensors(args, m):
    names = args.source or None
    if names is None:
        names = [n for n in sources.SOURCES if (n != "debugfs" or args.debugfs) and (n != "api" or not args.no_api)] + ["audio"]
    rs = filtered(all_readings(args, names), args)
    emit_readings(args, rs)


def cmd_summary(args, m):
    s = summary(all_readings(args, list(sources.FAST_SOURCES) + ["audio"]), m)
    log.event("summary", **s)
    if not args.json:
        print(json.dumps(s, indent=1, default=str))


def find(args, key):
    if key.startswith("/"):
        raw = sysfs.read(key)
        return {"id": key, "cat": "path", "dev": None, "attr": os.path.basename(key), "label": None,
                "value": raw, "unit": None, "raw": raw, "path": key, "writable": sysfs.writable(key)}
    names = [n for n in list(sources.SOURCES) + ["audio"]
             if n != "api" or key.startswith("vulkan.") or key.startswith("gl.")]
    rs = all_readings(args, names)
    for r in rs:
        if r["id"] == key:
            return r
    cand = [r["id"] for r in rs if key.lower() in r["id"].lower()]
    raise control.Refused("no reading %r%s" % (key, (" (did you mean: %s)" % ", ".join(cand[:8])) if cand else ""))


def cmd_get(args, m):
    r = find(args, args.key)
    emit_readings(args, [r])


def hold_until_signal(reason):
    """Keep the process alive until a signal, then put this session's
    changes back."""
    got = {"sig": None}

    def h(sig, frame):
        got["sig"] = sig

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, h)
    print("holding; Ctrl-C (or SIGTERM) restores this session's changes", file=sys.stderr)
    try:
        while got["sig"] is None:
            if fans.fan_entries() and any(e.get("session") == log.session() for e in fans.fan_entries()):
                lease = fans.read_lease() or {}
                fans.write_lease(15, lease.get("max_temp", fans.DEFAULT_MAX_TEMP))
            time.sleep(1)
    finally:
        restored, failed = control.restore(session=log.session(), reason=reason)
        log.event("hold_exit", restored=len(restored), failed=len(failed))
        print("restored %d, failed %d" % (len(restored), len(failed)), file=sys.stderr)


def report(args, res):
    log.event("result", result=res)
    if not args.json:
        print(json.dumps(res, indent=1, default=str))
    elif args.cmd in DOCUMENT_COMMANDS:
        print(json.dumps(res, default=str))


def cmd_set(args, m):
    r = find(args, args.key)
    if r["path"] and r["path"].startswith("alsa:"):
        _, card, numid = r["path"].split(":")
        res = control.apply_alsa(card, numid, r["attr"], args.value, m, args.allow_unknown, args.dry_run)
    else:
        res = control.apply_sysfs(r["path"], args.value, m, args.allow_unknown, args.dry_run)
    report(args, res)
    if args.hold and not args.dry_run:
        hold_until_signal("hold exit")


def cmd_watch(args, m):
    names = args.source or list(sources.FAST_SOURCES) + ["audio"]
    last = {}
    n = 0
    full_every = max(1, int(60 / max(args.interval, 0.1)))
    try:
        while True:
            rs = filtered(all_readings(args, names), args)
            cur = {r["id"]: r["value"] for r in rs}
            changed = {k: v for k, v in cur.items() if last.get(k) != v}
            if n % full_every == 0:
                log.event("sample", full=True, values=cur)
            elif changed:
                log.event("sample", full=False, values=changed)
            if not args.json:
                sys.stdout.write("\033[H\033[2J" if sys.stdout.isatty() else "")
                print("aurora-diag watch  %s  %s  every %.1fs (Ctrl-C quits)" % (m.board, time.strftime("%H:%M:%S"), args.interval))
                print_table(rs)
                sys.stdout.flush()
            last = cur
            n += 1
            if args.count and n >= args.count:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass


def cmd_fan(args, m):
    if args.fan_cmd == "list" or args.fan_cmd is None:
        fl = fans.fans()
        name, t = fans.hottest()
        d = {"fans": fl, "kernel_lease_s": fans.kernel_lease(), "hottest_die": [name, t],
             "guard": fans.guard_active(), "lease": fans.read_lease()}
        report(args, d)
    elif args.fan_cmd == "set":
        res = fans.set_fan(m, args.fan, args.rpm, args.lease, args.max_temp, args.allow_unknown, args.dry_run)
        report(args, res)
        if args.hold and not args.dry_run:
            hold_until_signal("hold exit")
    elif args.fan_cmd == "auto":
        restored, failed = fans.auto(reason=args.reason)
        report(args, {"restored": len(restored), "failed": len(failed)})


def cmd_fan_guard(args, m):
    fans.run_guard(args.max_temp)


def cmd_haptic(args, m):
    if args.h_cmd in (None, "show"):
        report(args, haptics.status(m))
    else:
        res = haptics.set_strength(m, args.press, args.release, args.allow_unknown, args.dry_run)
        report(args, res)
        if args.hold and not args.dry_run:
            hold_until_signal("hold exit")


def cmd_display(args, m):
    c = args.d_cmd
    if c in (None, "status"):
        report(args, {"connectors": display.status_connectors(), "wayland_color": display.wayland_color(),
                      "notch": display.notch_status(),
                      "backlight": display.brightness_path()})
    elif c == "notch":
        if args.state != "status":
            display.refuse_notch(args.state)
        report(args, display.notch_status())
    elif c == "brightness":
        report(args, display.set_brightness(m, args.value, args.allow_unknown))
    elif c == "reprobe":
        display.reprobe(args.connector)
        report(args, {"reprobed": args.connector})
    elif c == "power-save":
        report(args, display.power_save_set(args.mode))
    if getattr(args, "hold", False):
        hold_until_signal("hold exit")


def cmd_kbd(args, m):
    leds = [r for r in sources.backlight() if r["cat"] == "leds" and "kbd_backlight" in r["dev"] and r["attr"] == "brightness"]
    if not leds:
        raise control.Refused("no keyboard backlight LED")
    if args.value is None:
        report(args, {"led": leds[0]["dev"], "brightness": leds[0]["value"]})
        return
    report(args, control.apply_sysfs(leds[0]["path"], args.value, m, args.allow_unknown, args.dry_run))
    if args.hold:
        hold_until_signal("hold exit")


def cmd_audio(args, m):
    rs = filtered(audio.speaker_protection() + audio.alsa_controls(), args)
    emit_readings(args, rs)


def cmd_journal(args, m):
    es = control.journal_entries()
    log.event("journal", entries=es)
    if not args.json:
        if not es:
            print("no pending changes")
        for e in es:
            print("%-6s %-60s %s -> %s (restore %s) session %s" % (e["kind"], e["key"], e["original"], e.get("current"), e["restore"], e["session"]))


def cmd_restore(args, m):
    if args.from_log:
        return cmd_restore_from_log(args, m)
    if args.kind == ["fan"] or (args.kind and "fan" in args.kind):
        restored, failed = fans.auto(reason=args.reason)
        if args.kind != ["fan"]:
            r2, f2 = control.restore(session=args.session, kinds=[k for k in args.kind if k != "fan"], reason=args.reason)
            restored += r2
            failed += f2
    else:
        restored, failed = control.restore(session=args.session, kinds=args.kind, reason=args.reason)
        if not args.kind and not args.session:
            fans.auto(reason=args.reason)
    report(args, {"restored": [e["key"] for e in restored], "failed": [e["key"] for e in failed]})
    return 1 if failed else 0


def cmd_log(args, m):
    """Print (or follow) the JSON-lines log, optionally filtered."""
    path = args.log or log.log_path()
    events = set(args.event or [])

    def keep(rec):
        return ((not args.session or rec.get("session") == args.session)
                and (not events or rec.get("event") in events))

    def show(line):
        try:
            rec = json.loads(line)
        except ValueError:
            return
        if not keep(rec):
            return
        if args.json:
            sys.stdout.write(line if line.endswith("\n") else line + "\n")
        else:
            rest = {k: v for k, v in rec.items() if k not in ("ts", "mono", "host", "pid", "session", "event")}
            print("%s %s %-10s %s" % (rec.get("ts"), rec.get("session"), rec.get("event"),
                                      json.dumps(rest, default=str)[:300]))

    try:
        f = open(path)
    except OSError as e:
        raise control.Refused("cannot open log %s: %s" % (path, e))
    with f:
        lines = f.readlines()
        for line in (lines[-args.lines:] if args.lines else lines):
            show(line)
        sys.stdout.flush()
        while args.follow:
            line = f.readline()
            if line:
                show(line)
                sys.stdout.flush()
            else:
                time.sleep(0.5)


def changes_from_log(path, session=None):
    """The 'set' events in the log (oldest first), for restore --from-log."""
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("event") != "set":
                    continue
                if session and rec.get("session") != session:
                    continue
                out.append(rec)
    except OSError as e:
        raise control.Refused("cannot read log %s: %s" % (path, e))
    return out


def cmd_restore_from_log(args, m):
    """Write back the first original value of every path a logged session
    changed, newest change first. Used when the journal in /run is gone
    (another boot keeps nothing to restore, so this is for the same boot)."""
    changes = changes_from_log(args.log or log.log_path(), args.session)
    if not changes:
        raise control.Refused("no 'set' events%s in the log" % (" for session %s" % args.session if args.session else ""))
    first = {}
    for rec in changes:
        first.setdefault(rec["path"], rec)
    done, failed = [], []
    for path, rec in reversed(list(first.items())):
        kind = rec.get("kind", "sysfs")
        try:
            if kind in ("sysfs", "fan"):
                res = control.apply_sysfs(path, rec["original"], m, args.allow_unknown, args.dry_run)
            elif kind == "alsa":
                _, card, numid = path.split(":")
                res = control.apply_alsa(card, numid, rec.get("control", ""), rec["original"], m, args.allow_unknown, args.dry_run)
            else:
                raise control.Refused("kind %s is restored from the journal only" % kind)
            done.append(res)
        except (control.Refused, OSError) as e:
            failed.append({"path": path, "error": str(e)})
    report(args, {"restored": done, "failed": failed, "from_log": True})
    return 1 if failed else 0


def cmd_report(args, m):
    from . import report as rp
    rep = rp.build(m, summary)
    if not args.no_redact:
        rep = rp.redact(rep)
    paths = rp.write(rep, args.output) if args.output else None
    log.event("report", files=paths, elapsed_s=rep["elapsed_s"])
    if args.json:
        print(json.dumps(rep, default=str))
    else:
        sys.stdout.write(rp.text(rep))
        if paths:
            print("written: %s %s" % paths, file=sys.stderr)


def cmd_status(args, m):
    """What works on this Mac: software, every block reported vs working,
    GPU APIs and services."""
    from . import status
    doc = status.build(m, api=not args.no_api)
    log.event("status", counts=doc["counts"], fleet=doc["software"]["kernel"].get("fleet"), elapsed_s=doc["elapsed_s"])
    if getattr(args, "upload_dry_run", False):
        from . import telemetry
        try:
            event = telemetry.submit_status(doc, url=args.upload_url, dry_run=True)
        except (ValueError, RuntimeError) as e:
            print("aurora-diag: %s" % e, file=sys.stderr)
            return 2
        print(json.dumps(event, indent=2, ensure_ascii=False, default=str))
        return 0
    if args.json:
        print(json.dumps(doc, default=str))
    else:
        sys.stdout.write(status.text(doc))
    if getattr(args, "upload", False):
        from . import telemetry
        try:
            telemetry.submit_status(doc, url=args.upload_url, yes=bool(args.yes))
        except (ValueError, RuntimeError) as e:
            print("aurora-diag: %s" % e, file=sys.stderr)
            return 2
    return status.exit_code(doc)


def cmd_gpu(args, m):
    from . import gpu
    res = {"devices": gpu.gpus(), "readings": {r["id"]: r["value"] for r in gpu.readings()},
           "processes": gpu.per_process(), "mesa": gpu.mesa()}
    if not args.no_api:
        res["vulkan"] = gpu.vulkan()
        res["gl"] = gpu.gl()
    report(args, res)


def cmd_check(args, m):
    from . import check
    res = check.run(m, only=args.only, expect=args.expect, api=not args.no_api, timeout=args.timeout)
    log.event("check", result=res["result"], counts=res["counts"], baseline=args.expect,
              failures=[r for r in res["checks"] if r["level"] in ("warn", "fail")])
    if args.json:
        print(json.dumps(res, default=str))
    else:
        sys.stdout.write(check.render(res, args.quiet, args.verbose))
    return res["exit"]


def cmd_ane(args, m):
    from . import ane
    from .probe import timed
    res, err = timed(ane.collect, 8)
    if err:
        res = {"schema": "aurora-diag/ane", "version": 1, "error": err}
    else:
        res["checks"] = ane.checks(res)
    report(args, res)
    return 2 if err else 0


def cmd_compare(args, m):
    from . import ane, clocks, comparison
    from .probe import timed
    res, err = timed(lambda: comparison.build(m.as_dict(), sources.collect(["hwmon"]),
                                              clocks.all_clocks(), ane.collect()), 15)
    if err:
        res = {"schema": comparison.SCHEMA, "version": 1, "error": err, "rows": []}
    report(args, res)
    return 2 if res.get("error") else 0


def cmd_show(args, m):
    """One category (or all) as the dashboard's drill-down shows it."""
    from . import sections
    names = sections.ORDER if args.name in (None, "all") else [sections.resolve(args.name)]
    if "cpu" in names:
        sections.cpu()   # first sample: the second one gives live per-core load
        time.sleep(args.interval)
    secs = sections.collect(names)
    log.event("show", categories=names, levels={n: s["level"] for n, s in secs.items()})
    if args.json:
        print(json.dumps(secs[names[0]] if len(names) == 1 else {"schema": "aurora-diag/show", "version": 1,
                                                               "host": os.uname().nodename, "kernel": os.uname().release,
                                                               "sections": secs}, default=str))
    else:
        for n in names:
            sys.stdout.write(sections.render(secs[n]) + "\n")


def cmd_demo(args, m):
    """List the demos, or run one: live ones draw in the terminal until
    Ctrl-C (or --seconds), quick runs print their output and result, apps
    run until Ctrl-C and then their off command runs."""
    from . import demos
    if not args.name:
        inv = demos.inventory()
        if args.json:
            print(json.dumps({"schema": "aurora-diag/demos", "version": 1, "host": os.uname().nodename, "demos": inv}, default=str))
            return 0
        for d in inv:
            print("%-7s %-15s %-7s %s" % ({"ok": "READY"}.get(d["level"], d["level"].upper()), d["name"], d["kind"], d["detail"]))
        print("\naurora-diag demo NAME runs one (nothing runs until you ask). --dry-run shows the command.")
        return 0
    demo = demos.get(args.name)
    level, detail = demo.probe()
    if args.stop:
        out = demos.stop(demo, None)
        print(out or "stopped %s" % demo.name)
        return 0
    if level not in ("ok", "warn"):
        print("%s: not available here: %s" % (demo.name, detail), file=sys.stderr)
        return 2
    if demo.name == "whitepoint" and args.set:
        before, after = demos.whitepoint_set(args.set == "on")
        print("ambient white point: %s -> %s" % (before, after))
        return 0
    if demo.kind == "live":
        st = demos.MotionState()
        wp = demos.WhitePointState()
        t_end = time.monotonic() + args.seconds if args.seconds else None
        try:
            while True:
                if demo.name == "whitepoint":
                    s = demos.whitepoint_sample()
                    wp.feed(s)
                    if args.json:
                        print(json.dumps(s, default=str), flush=True)
                    else:
                        sys.stdout.write("\x1b[H\x1b[2J" + "\n".join(demos.whitepoint_plain(demos.whitepoint_art(s, wp))) +
                                         "\n\n  Ctrl-C stops. aurora-diag demo whitepoint --set on|off changes the setting.\n")
                        sys.stdout.flush()
                    time.sleep(1.0)
                elif demo.name == "motion":
                    s = demos.motion_sample()
                    st.feed(s)
                    if args.json:
                        print(json.dumps(dict(s, heading_deg=st.heading, tilt=demos.tilt(s["accel"]) if s.get("accel") and None not in s["accel"] else None)), flush=True)
                    else:
                        sys.stdout.write("\x1b[H\x1b[2J" + "\n".join(demos.motion_art(s, st)) + "\n\n  Ctrl-C stops.\n")
                        sys.stdout.flush()
                    time.sleep(0.1 if not args.json else 0.5)
                else:
                    from . import sections
                    sec = sections.audio_section()
                    if args.json:
                        print(json.dumps(sec, default=str), flush=True)
                    else:
                        sys.stdout.write("\x1b[H\x1b[2J" + sections.render(sec) + "\n  Ctrl-C stops. Nothing plays.\n")
                        sys.stdout.flush()
                    time.sleep(1.0)
                if t_end and time.monotonic() >= t_end:
                    break
        except KeyboardInterrupt:
            pass
        return 0
    cmd = demo.command()
    if args.dry_run or not cmd:
        print(" ".join(cmd) if cmd else "no command for %s here" % demo.name)
        return 0 if cmd else 2
    print("%s: %s\nrunning: %s%s" % (demo.title, demo.what, " ".join(cmd),
                                      "\n(Ctrl-C stops it)" if demo.kind == "launch" else ""), file=sys.stderr)
    p = demos.spawn(demo, cmd)
    out = []
    try:
        for line in p.stdout:
            out.append(line)
            if not args.json:
                sys.stdout.write(line)
        rc = p.wait()
    except KeyboardInterrupt:
        demos.stop(demo, p)
        rc = 130
    res, r = demos.result_line(demo, "".join(out))
    if args.json:
        print(json.dumps({"demo": demo.name, "exit": rc, "result": r, "summary": res,
                          "reference": demo.reference() if demo.reference else None}, default=str))
    elif res:
        print("\nresult: " + res)
    return 0 if rc == 0 else 1


def cmd_mic_standard(args, m):
    from . import micstandard
    return micstandard.main(args)


def cmd_privacy_demo(args, m):
    from . import privacydemo
    return privacydemo.main(args)


def cmd_panic_log(args, m):
    """The last panic iBoot kept for the next OS, and Linux's own crash
    dumps from kdump (read only; needs root)."""
    from . import paniclog
    results = paniclog.find(args.device)
    kpath, ktarget = paniclog.kdump_config()
    if args.kdump_dir:
        kpath, ktarget = args.kdump_dir, None
    dumps = [] if ktarget else paniclog.linux_dumps(kpath)
    kdoc = {"path": kpath, "target": ktarget, "dumps": dumps}
    if not results:
        msg = "no panic-log namespace found (an Apple NVMe namespace other than 1, at most 16 MiB)"
        if args.json:
            print(json.dumps({"schema": "aurora-diag/panic-log", "version": 1, "results": [], "error": msg,
                              "linux": kdoc}))
        else:
            print(msg)
            for ln in paniclog.describe_linux(dumps, kpath, ktarget, lines=10 ** 6 if args.full else args.lines):
                print(ln)
        return 0 if dumps else 1
    saved = []
    if args.save:
        for res in results:
            raw = paniclog.read_device(res["device"]) if args.raw and res.get("state") == "record" else None
            for rec in res.get("records", []):
                saved += paniclog.save(rec, args.save, raw)
    log.event("panic-log", results=[{k: v for k, v in r.items() if k != "records"} for r in results],
              records=[{k: v for k, v in rec.items() if k not in ("panic_text", "other_text")}
                       for r in results for rec in r.get("records", [])], saved=saved,
              linux=[{k: v for k, v in d.items() if k != "excerpt"} for d in dumps])
    if args.json:
        if not args.full:
            for d in dumps:
                d["excerpt"] = d.get("excerpt", [])[:args.lines]
        doc = {"schema": "aurora-diag/panic-log", "version": 1, "results": results, "saved": saved,
               "linux": kdoc}
        if not args.full:
            for r in doc["results"]:
                for rec in r.get("records", []):
                    rec["panic_text"] = "\n".join(rec["panic_text"].splitlines()[:args.lines])
        print(json.dumps(doc, default=str))
    else:
        for res in results:
            for ln in paniclog.describe(res, lines=10 ** 6 if args.full else args.lines):
                print(ln)
        for ln in paniclog.describe_linux(dumps, kpath, ktarget, lines=10 ** 6 if args.full else args.lines):
            print(ln)
        for path in saved:
            print("saved " + path)
    if any(r.get("state") == "error" for r in results):
        return 2
    return 0


def cmd_coverage(args, m):
    """Every category item, present or absent with the reason."""
    from . import sections
    secs = sections.collect([n for n in sections.ORDER if n != "health"])
    rows = sections.coverage(secs)
    log.event("coverage", items=len(rows), absent=sum(1 for r in rows if r["level"] == "absent"))
    if args.json:
        print(json.dumps({"schema": "aurora-diag/coverage", "version": 1, "host": os.uname().nodename,
                          "kernel": os.uname().release, "items": rows}, default=str))
        return
    w = max(len(r["item"]) for r in rows) if rows else 10
    for r in rows:
        print("%-8s %-9s %-*s %s" % (r["level"].upper(), r["section"], min(w, 26), r["item"][:26], r["detail"]))


def cmd_snapshot(args, m):
    from . import snapshot
    snap = snapshot.build(m, api=not args.no_api)
    text = json.dumps(snap, indent=1, default=str)
    if args.output:
        with open(args.output, "w") as f:
            f.write(text + "\n")
        log.event("snapshot", file=args.output, elapsed_s=snap["elapsed_s"], probe_errors=snap["probe_errors"])
        if not args.json:
            print("snapshot written to %s (%d subsystems, %d services, %d sensor channels, %.1fs)" % (
                args.output, len(snap["subsystems"]), len(snap["services"]), len(snap["sensors"]), snap["elapsed_s"]),
                file=sys.stderr)
    if args.json or not args.output:
        print(text)


def cmd_diff(args, m):
    from . import snapshot
    a, b = snapshot.load(args.old), snapshot.load(args.new)
    ch = snapshot.diff(a, b)
    if args.quiet:
        ch = [c for c in ch if c["severity"] == "regression"]
    regress = sum(1 for c in ch if c["severity"] == "regression")
    log.event("diff", old=args.old, new=args.new, regressions=regress, changes=len(ch))
    if args.json:
        print(json.dumps({"schema": "aurora-diag/diff", "version": 1, "old": args.old, "new": args.new,
                          "old_kernel": a["kernel"]["release"], "new_kernel": b["kernel"]["release"],
                          "regressions": regress, "changes": ch}, default=str))
    else:
        print("%s (%s) -> %s (%s)" % (args.old, a["kernel"]["release"], args.new, b["kernel"]["release"]))
        sys.stdout.write(snapshot.render_diff(ch))
    return 2 if regress else (1 if ch else 0)


def cmd_clocks(args, m):
    from . import clocks
    report(args, clocks.all_clocks())


def cmd_subsys(args, m):
    from . import subsystems
    subs = subsystems.subsystems()
    if not args.all:
        subs = [s for s in subs if s["kind"] == "block"]
    if args.json:
        for s in subs:
            log.event("subsystem", **s)
        return
    log.event("subsystems", count=len(subs))
    for s in subs:
        print("%-5s %-34s %-22s %s" % (s["state"]["level"].upper(), (s.get("title") or s["block"])[:34], s["name"][:22], s["state"]["why"][:110]))


def cmd_services(args, m):
    from . import services
    report(args, services.all_services())


def cmd_screenshot(args, m):
    try:
        from . import dashboard, tui_textual
    except ImportError as e:
        raise control.Refused("screenshots need Textual (python3-textual): %s" % e)
    from . import report as rp
    cap = dashboard.load(args.snapshot)
    prefix = args.prefix or args.host
    if not args.no_redact:
        cap = dashboard.redact(cap, args.host)
        # Named after the board, like a report: the file names carry no host name either.
        prefix = prefix or rp._safe_name_part((cap.get("machine") or {}).get("board"), default="capture")
    elif args.host:
        cap["host"] = args.host
    files = tui_textual.screenshots(cap, args.output, prefix or cap.get("host", "capture"),
                                    args.tab.split(",") if args.tab else None,
                                    "textual-light" if args.light else "textual-dark", args.png)
    log.event("screenshot", files=files)
    for f in files:
        print(f)


def cmd_tui(args, m):
    if args.dump:
        from . import dashboard
        print(dashboard.dump(m, args.dump))
        return
    if not args.curses:
        try:
            from . import tui_textual
        except ImportError as e:
            if args.snapshot:
                raise control.Refused("showing a capture needs Textual (python3-textual): %s" % e)
            print("Textual is not installed (python3-textual / python-textual): using the plain view", file=sys.stderr)
        else:
            return tui_textual.run(args, m)
    from . import tui
    tui.run(args, m)


def cmd_dj_check(args, m):
    from . import djcheck
    return djcheck.run_check(args)


def cmd_log_path(args, m):
    print(log.log_path())


def cmd_irq_watch(args, m):
    from . import interrupts
    doc = interrupts.capture(args.interval, args.samples)
    print(json.dumps(doc, allow_nan=False) if args.json else interrupts.render(doc))
    return 1 if any(s["status"] != "ok" or any(r["state"] != "ok"
                   and r["reason"] != "initial_baseline" for r in s["rows"])
                   for s in doc["readings"]) else 0


def cmd_suite(args, m):
    from . import suite, suites
    if args.list:
        avail = [
            {"name": mod.NAME, "title": mod.TITLE, "description": mod.DESCRIPTION, "cells": list(mod.CELLS)}
            for mod in suites.discover()
        ]
        if args.json:
            print(json.dumps({"schema": "aurora-diag/suite-list", "version": 1, "suites": avail}, default=str))
        else:
            for s in avail:
                print("%-10s %-24s cells=%-28s %s" % (
                    s["name"], s["title"], ",".join(s["cells"]), s["description"]))
        return 0
    if args.sleep_seconds < 5 or args.sleep_seconds > 60:
        raise ValueError("--sleep-seconds must be between 5 and 60")
    opts = suite.default_options(
        timeout=args.timeout,
        no_api=args.no_api,
        audible=args.audible,
        owner_allow_audible=bool(args.owner_allow_audible or os.environ.get("AURORA_DIAG_OWNER_ALLOW_AUDIBLE") == "1"),
        sleep=args.sleep,
        sleep_mode=args.sleep_mode,
        sleep_seconds=args.sleep_seconds,
    )
    doc = suite.run_suites(m, names=args.names or None, options=opts)
    paths = suite.write(doc, args.output) if args.output else None
    log.event("suite", board=doc.get("board"), result=doc["result"], exit=doc["exit"],
              counts=doc["counts"], suites=list((doc.get("suites") or {}).keys()),
              files=paths, elapsed_s=doc["elapsed_s"])
    if args.json:
        print(json.dumps(doc, default=str))
    else:
        sys.stdout.write(suite.render(doc, verbose=args.verbose))
        if paths:
            print("written: %s %s" % paths, file=sys.stderr)
    return doc["exit"]


def cmd_gate(args, m):
    from . import gates
    sub = args.gate_cmd or "all"
    if sub == "flatpak":
        from .flatpak_gate import gate_flatpak
        doc = gate_flatpak(m, args.ref)
    elif sub == "session":
        from .session_gate import gate_session
        doc = gate_session(m, args.kind, args.pid)
    elif sub in ("platform", "shipping"):
        from .platform_gate import gate_platform
        opts = dict(outputs=args.require_output, require_mtp=args.require_mtp, require_clpc=args.require_clpc,
                    before=args.after_usb[0] if args.after_usb else args.after_sleep, mode=args.sleep_mode,
                    reconnect=args.after_usb[1] if args.after_usb else None)
        if sub == "shipping":
            doc = gates.gate_all(m, platform=opts, duration=args.seconds)
        else:
            doc = gate_platform(m, **opts)
    elif sub == "gpu-scale":
        doc = gates.gate_gpu_scale(m, timeout=args.timeout)
    elif sub == "video":
        doc = gates.gate_video(m, timeout=args.timeout)
    elif sub == "power":
        doc = gates.gate_power(m, duration=args.seconds, max_pstr_w=args.max_watts, scenario=args.scenario)
    elif sub == "display":
        doc = gates.gate_display(m, require_external=args.require_external)
    else:
        doc = gates.gate_all(m, timeout=getattr(args, "timeout", 15.0),
                             duration=getattr(args, "seconds", 30.0),
                             max_pstr_w=getattr(args, "max_watts", None),
                             require_external=getattr(args, "require_external", False))
    log.event("gate", gate=doc["gate"], result=doc["result"], exit=doc["exit"],
              counts=doc["counts"], elapsed_s=doc["elapsed_s"])
    if args.json:
        print(json.dumps(doc, default=str))
    else:
        sys.stdout.write(gates.render(doc))
    return doc["exit"]


def parser():
    p = argparse.ArgumentParser(prog="aurora-diag", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version="aurora-diag " + __version__)
    p.add_argument("--json", action="store_true", help="JSON lines on stdout (the same records as the log)")
    p.add_argument("--log", help="log file (default /var/log/aurora-diag/aurora-diag.jsonl as root, else $XDG_STATE_HOME/aurora-diag/)")
    p.add_argument("--allow-unknown", action="store_true", help="allow changes on a machine whose SoC this tool does not know")
    p.add_argument("--dry-run", action="store_true", help="check a change against the policy and show it, without writing")
    sub = p.add_subparsers(dest="cmd")

    def filt(sp):
        sp.add_argument("--cat", action="append", help="only this category (repeatable): temp power fan iio thermal cooling battery cpufreq devfreq display backlight leds typec usb input radio net bt v4l2 regulator coproc driver modparam sep debugfs speaker audio")
        sp.add_argument("--source", action="append", help="only this source (repeatable): " + " ".join(list(sources.SOURCES) + ["audio"]))
        sp.add_argument("--grep", help="regex over id, label and device")
        sp.add_argument("--all-params", action="store_true", help="every module's parameters, not just platform ones")

    sub.add_parser("machine", help="what this machine is and what the tool can do on it")
    for name in ("list", "sensors"):
        s = sub.add_parser(name, help="every reading the kernel and the drivers expose" if name == "list" else "same as list")
        filt(s)
        s.add_argument("--debugfs", action="store_true", help="include allowlisted debugfs reports (root)")
        s.add_argument("--no-api", action="store_true", help="skip Vulkan and GL (they run vulkaninfo and an EGL probe)")
    s = sub.add_parser("summary", help="the headline numbers")
    filt(s)
    s = sub.add_parser("get", help="one reading by id or path")
    s.add_argument("key")
    s = sub.add_parser("set", help="change any writable attribute the policy allows (journalled)")
    s.add_argument("key")
    s.add_argument("value")
    s.add_argument("--hold", action="store_true", help="stay in the foreground and restore on exit")
    s = sub.add_parser("watch", help="live view; logs changed values")
    filt(s)
    s.add_argument("--interval", type=float, default=1.0)
    s.add_argument("--count", type=int, default=0, help="stop after N samples")

    f = sub.add_parser("fan", help="fans: list, set a speed under a watchdog, back to auto")
    fs = f.add_subparsers(dest="fan_cmd")
    fs.add_parser("list")
    x = fs.add_parser("set")
    x.add_argument("fan", type=int)
    x.add_argument("rpm", type=int, help="0 hands the fan back to the SMC")
    x.add_argument("--lease", type=int, default=fans.DEFAULT_LEASE, help="seconds before the guard hands the fan back (default 600; the kernel does it after macsmc_hwmon.fan_lease_s, 120 by default)")
    x.add_argument("--max-temp", type=float, default=fans.DEFAULT_MAX_TEMP, help="die temperature at which the guard hands every fan back (default 90, max 100)")
    x.add_argument("--hold", action="store_true")
    x = fs.add_parser("auto")
    x.add_argument("--reason", default="fan auto")
    x = sub.add_parser("fan-guard")
    x.add_argument("--max-temp", type=float, default=fans.DEFAULT_MAX_TEMP)

    h = sub.add_parser("haptic", help="trackpad click strength (live, restorable)")
    hs = h.add_subparsers(dest="h_cmd")
    hs.add_parser("show")
    x = hs.add_parser("set")
    x.add_argument("press", type=lambda v: int(v, 0))
    x.add_argument("release", type=lambda v: int(v, 0))
    x.add_argument("--hold", action="store_true")

    d = sub.add_parser("display", help="notch, brightness, connector reprobe, Mutter power save")
    ds = d.add_subparsers(dest="d_cmd")
    ds.add_parser("status")
    x = ds.add_parser("notch", help="whether the notch rows are in use, and how to change it")
    # on, off and --hold are only parsed to name the command that replaced them.
    x.add_argument("state", nargs="?", choices=["status", "on", "off"], default="status")
    x.add_argument("--hold", action="store_true", help=argparse.SUPPRESS)
    x = ds.add_parser("brightness")
    x.add_argument("value", help="absolute or N%%")
    x.add_argument("--hold", action="store_true")
    x = ds.add_parser("reprobe")
    x.add_argument("connector", help="e.g. card2-eDP-1")
    x = ds.add_parser("power-save")
    x.add_argument("mode", type=int)
    x.add_argument("--hold", action="store_true")

    x = sub.add_parser("kbd", help="keyboard backlight")
    x.add_argument("value", nargs="?")
    x.add_argument("--hold", action="store_true")
    x = sub.add_parser("audio", help="speaker protection state and ALSA controls (read only for protection)")
    filt(x)
    sub.add_parser("journal", help="changes not yet restored")
    x = sub.add_parser("restore", help="put back journalled changes (all by default) and hand fans to the SMC")
    x.add_argument("--session")
    x.add_argument("--kind", action="append", help="sysfs fan alsa hid mutter")
    x.add_argument("--reason", default="restore")
    x.add_argument("--from-log", action="store_true", help="restore the original values of the 'set' events in the log (use --session to pick one)")
    x = sub.add_parser("log", help="print or follow the JSON-lines log")
    x.add_argument("-n", "--lines", type=int, default=50, help="last N lines (0 = all)")
    x.add_argument("-f", "--follow", action="store_true")
    x.add_argument("--session")
    x.add_argument("--event", action="append", help="only this event (repeatable): set refuse restored sample ...")
    x = sub.add_parser("report", help="one bug report: machine, kernel, firmware, GPU, Mesa, Vulkan, GL, sensors")
    x.add_argument("-o", "--output", help="also write the JSON and text report into this directory")
    x.add_argument("--no-redact", action="store_true",
                   help="keep host and user names, MAC/IP addresses, serial, Wi-Fi names and UUIDs (local use only)")
    x = sub.add_parser("status", help="what works: kernel, fleet, boot chain, firmware, each block reported vs working, GPU APIs, services")
    x.add_argument("--no-api", action="store_true", help="skip Vulkan and GL")
    x.add_argument("--upload", action="store_true",
                   help="optionally upload redacted device qualification status to Aurora Silicon telemetry (prompts unless --yes)")
    x.add_argument("--upload-dry-run", action="store_true",
                   help="print the redacted telemetry upload envelope without sending any network request")
    x.add_argument("--upload-url", metavar="URL",
                   help="override the telemetry ingest URL (default: https://telemetry.aurorasilicon.org/v1/events)")
    x.add_argument("--yes", action="store_true",
                   help="skip interactive confirmation when --upload is passed")
    x = sub.add_parser("gpu", help="GPU: DRM devices, driver stats, clients, Mesa, Vulkan, GL")
    x.add_argument("--no-api", action="store_true", help="skip Vulkan and GL")
    x = sub.add_parser("check", help="pass/warn/fail per subsystem, service and probe; exit 0/1/2")
    x.add_argument("--only", help="comma list of groups or names (subsys,service,kernel,sensors,gpu,sep,dcp,...)")
    x.add_argument("--expect", help="baseline snapshot from a known-good boot: anything it had that is missing now fails")
    x.add_argument("--quiet", "-q", action="store_true", help="print only warnings and failures")
    x.add_argument("--verbose", "-v", action="store_true", help="list every row, infrastructure and skipped ones too")
    x.add_argument("--no-api", action="store_true", help="skip the Vulkan and GL probes")
    x.add_argument("--timeout", type=float, default=8.0, help="deadline per probe in seconds (default 8)")
    x = sub.add_parser("snapshot", help="save the machine's state for diff / check --expect")
    x.add_argument("-o", "--output", help="file to write (default: stdout)")
    x.add_argument("--no-api", action="store_true", help="skip Vulkan and GL")
    x = sub.add_parser("diff", help="what changed between two snapshots (exit 2 on regressions)")
    x.add_argument("old")
    x.add_argument("new")
    x.add_argument("--quiet", "-q", action="store_true", help="only regressions")
    sub.add_parser("clocks", help="CPU policies, DT DVFS ladders, devfreq, memory")
    x = sub.add_parser("subsys", help="every hardware block: DT, driver, firmware, devices, last error")
    x.add_argument("--all", action="store_true", help="include infrastructure nodes (DARTs, mailboxes, ...)")
    sub.add_parser("services", help="userspace services, Touch ID state, speaker protection")
    sub.add_parser("ane", help="ANE devices, firmware, clients, power, health and saved benchmark")
    sub.add_parser("compare", help="passive Linux readings vs the J616s macOS baseline")
    x = sub.add_parser("show", help="one category as the dashboard's drill-down shows it: " + ", ".join(
        ["health", "thermal", "cpu", "gpu", "memory", "display", "radio", "storage", "power", "audio", "engines", "sensors", "system", "all"]))
    x.add_argument("name", nargs="?", default="all")
    x.add_argument("--interval", type=float, default=0.5, help="CPU sampling interval for per-core load (default 0.5 s)")
    sub.add_parser("coverage", help="every category item: present, or absent with the reason")
    x = sub.add_parser("demo", help="list the demos, or run one (motion, speakers, ave, avd, ane, gpu, camera-*, captions-*, ...)")
    x.add_argument("name", nargs="?")
    x.add_argument("--seconds", type=float, default=0, help="live demos: stop after N seconds")
    x.add_argument("--stop", action="store_true", help="run the demo's off command (camera, mic denoise)")
    x.add_argument("--set", choices=["on", "off"], help="whitepoint: turn ambient white point adaptation on or off (user setting)")
    x = sub.add_parser("privacy-demo", help="camera and microphones on/off to see the privacy indicator (window, or headless with --camera/--hq-mic/--lp-mic)")
    x.add_argument("--camera", action="store_true", help="headless: run the camera (frames are dropped)")
    x.add_argument("--hq-mic", action="store_true", help="headless: run the main microphone")
    x.add_argument("--lp-mic", action="store_true", help="headless: run the low-power microphone")
    x.add_argument("--seconds", type=float, help="headless: run for N seconds (default 10)")
    x.add_argument("--loopback", action="store_true", help="headless: play the microphones to the default output (use headphones)")
    x.add_argument("--list", action="store_true", help="what this Mac has (camera, main and low-power microphone)")
    x.add_argument("--window", action="store_true", help="open the window with the given sources already on (and close it after --seconds)")
    x.add_argument("--hide-picture", action="store_true", help="window: start with the camera picture hidden (the camera still runs)")
    x = sub.add_parser("screenshot", help="render dashboard tabs of a capture to SVG (and PNG with --png)")
    x.add_argument("snapshot", help="a capture from `tui --dump FILE`")
    x.add_argument("-o", "--output", default=".", help="directory (default .)")
    x.add_argument("--prefix", help="file name prefix (default: --host, else the board; with --no-redact the capture's host)")
    x.add_argument("--host", help="show this name instead of the capture's hostname (default: <host>)")
    x.add_argument("--tab", help="comma list of tabs (overview,sensors,clocks,fans,gpu,ane,compare,subsys,services,coverage,log) "
                   "and drill-downs (show-cpu, show-health, show-audio, ...)")
    x.add_argument("--light", action="store_true", help="light theme")
    x.add_argument("--no-redact", action="store_true", help="keep Wi-Fi names, MAC addresses, login names and the host name (redacted by default)")
    x.add_argument("--png", action="store_true", help="also write PNGs (rsvg-convert, cairosvg, or qlmanage+sips on macOS)")
    x = sub.add_parser("tui", help="interactive dashboard for humans")
    x.add_argument("--snapshot", help="show a saved `list --json` capture instead of this machine (read only)")
    x.add_argument("--curses", action="store_true", help="the plain curses view even when Textual is installed")
    x.add_argument("--dump", metavar="FILE", help="write a capture of everything the dashboard shows (10 s of samples) and exit")
    x = sub.add_parser("panic-log", help="the last panic iBoot kept for the next OS (macOS today) and Linux's kdump crash dumps, read only; needs root")
    x.add_argument("--device", help="read this block device instead of finding the panic-log namespace")
    x.add_argument("--lines", type=int, default=12, help="panic text lines to show (default 12)")
    x.add_argument("--full", action="store_true", help="the whole panic text")
    x.add_argument("--save", metavar="DIR", help="write the panic text (and other log) to DIR, mode 0600")
    x.add_argument("--raw", action="store_true", help="with --save, also the whole namespace image (holds machine identifiers)")
    x.add_argument("--kdump-dir", metavar="DIR", help="list kdump crash directories here instead of the path in /etc/kdump.conf")
    sub.add_parser("log-path", help="where the log goes")
    x = sub.add_parser("irq-watch", help="bounded read-only error-handler IRQ rates; no defect verdict")
    x.add_argument("--interval", type=float, default=1.0, help="seconds between reads (0.1..5, default 1)")
    x.add_argument("--samples", type=int, default=3, help="intervals after baseline (1..60, total at most 30s)")
    x = sub.add_parser("mic-standard", help="does this Mac follow the built-in microphone standard (ALSA names/order, one PipeWire microphone, no lpai node); read only unless --gate")
    x.add_argument("--user", help="the desktop user whose PipeWire session to read (default: the sudo user)")
    x.add_argument("--gate", action="store_true", help="also open the lpai PCM for a second: where the node routes it to an indicator (apple,lpai-indicator) it must capture with the panel on and be refused (EPERM) with it off; without that route it must capture (INFO)")
    x = sub.add_parser("dj-check", help="speaker fix, speaker info, Touch ID and radio checks with a PASS/FAIL table and a redacted report (root)")
    x.add_argument("--no-listen", action="store_true", help="skip the optional listening step (no prompt, no sound)")
    x.add_argument("--user", help="the desktop user whose PipeWire session to read (default: the sudo user)")
    x.add_argument("--out", help="report path without extension (default: ~user/aurora-dj-check-<time>)")

    x = sub.add_parser("suite", help="read-only integration verification suites with hardware-validation cell output; exit 0/1/2")
    x.add_argument("names", nargs="*", help="suite names to run (default: all registered suites)")
    x.add_argument("--list", action="store_true", help="list available suites and their hardware-validation cell IDs")
    x.add_argument("--timeout", type=float, default=15.0, help="per-probe deadline in seconds (default 15)")
    x.add_argument("--no-api", action="store_true", help="skip GL/Vulkan/gpubench smoke probes")
    x.add_argument("--audible", action="store_true", help="opt-in audio playback check (requires --owner-allow-audible and active speakerguardd v2)")
    x.add_argument("--owner-allow-audible", action="store_true", help="confirm the machine owner permits audible playback")
    x.add_argument("--sleep", action="store_true", help="opt-in actual suspend/resume test using the PMU RTC (disabled by default)")
    x.add_argument("--sleep-mode", choices=("s2idle", "deep"), default="s2idle", help="mem_sleep mode when --sleep is set (default s2idle)")
    x.add_argument("--sleep-seconds", type=int, default=15, help="RTC wake timer in seconds for --sleep (5..60, default 15)")
    x.add_argument("-o", "--output", metavar="DIR", help="also write redacted <board>-suite.json and <board>-suite.txt into DIR")
    x.add_argument("-v", "--verbose", action="store_true", help="show skipped checks in human output")

    g = sub.add_parser("gate", help="shipping validation gates (shipping, flatpak, session, platform, gpu-scale, video, power, display, all); exit 0/1/2")
    gs = g.add_subparsers(dest="gate_cmd")
    x = gs.add_parser("flatpak", help="check the renderer in an installed Flatpak sandbox")
    x.add_argument("ref", help="app ID or org.freedesktop.Platform//branch")
    x = gs.add_parser("session", help="check the desktop user's running app without collecting its command line")
    x.add_argument("kind", choices=("browser", "steam", "proton", "mesa"),
                   help="use mesa to compare the app's mapped graphics libraries with the host")
    x.add_argument("--pid", type=int, required=True, help="application PID owned by the desktop user")
    from .platform_gate import output_spec
    shipping = gs.add_parser("shipping", help="run platform, GPU, video, power and display gates")
    shipping.add_argument("--seconds", type=float, default=10, help="power sampling duration")
    platform = gs.add_parser("platform", help="read-only boot inventory and optional same-boot resume check")
    for x in (platform, shipping):
        x.add_argument("--require-output", action="append", default=[], type=output_spec,
                       help="repeat for independent active outputs, e.g. dcp:DP:3840x2160@120")
        x.add_argument("--require-mtp", action="store_true", help="require keyboard and trackpad (automatic on MacBook)")
        x.add_argument("--require-clpc", action="store_true", help="require a bound CLPC platform device alongside PMP")
        transition = x.add_mutually_exclusive_group()
        transition.add_argument("--after-usb", nargs=2, metavar=("BEFORE.json", "PORT"),
                                help="verify a software reconnect at the named USB port, e.g. 2-1.4")
        transition.add_argument("--after-sleep", metavar="BEFORE.json", help="compare with pre-sleep platform JSON")
        x.add_argument("--sleep-mode", choices=("deep", "s2idle"), default="deep", help="expected resume mode")
    x = gs.add_parser("gpu-scale", help="GPU OPP table, bounded headless workload, busy/fdinfo scaling, 0 new GPU/DART dmesg errors")
    x.add_argument("--timeout", type=float, default=15.0, help="workload deadline in seconds (default 15)")
    x = gs.add_parser("video", help="V4L2 discovery, VA-API VLD check, stateless decode & M2M encode, 0 new V4L2/DART dmesg errors")
    x.add_argument("--timeout", type=float, default=30.0, help="per-probe deadline in seconds (default 30)")
    x = gs.add_parser("power", help="sample macsmc_hwmon power rails and battery at 1 Hz with optional watt/baseline checks")
    x.add_argument("--scenario", choices=("idle", "browser", "game", "unspecified"), default="unspecified")
    x.add_argument("--seconds", type=float, default=30.0, help="sampling duration in seconds (default 30)")
    x.add_argument("--max-watts", type=float, default=None, help="fail if median Total System Power (PSTR) exceeds this limit")
    x = gs.add_parser("display", help="internal panel and connected external connectors (EDID, modes, VRR/ProMotion, 0 new DCP/DRM errors)")
    x.add_argument("--require-external", action="store_true", help="fail if no external display is connected")
    x = gs.add_parser("all", help="run gpu-scale, video, power and display gates")
    x.add_argument("--timeout", type=float, default=15.0, help="GPU workload deadline in seconds (default 15)")
    x.add_argument("--seconds", type=float, default=30.0, help="power sampling duration in seconds (default 30)")
    x.add_argument("--max-watts", type=float, default=None, help="fail if median Total System Power (PSTR) exceeds this limit")
    x.add_argument("--require-external", action="store_true", help="fail if no external display is connected")
    return p


COMMANDS = {
    "machine": cmd_machine, "sensors": cmd_sensors, "list": cmd_sensors, "log": cmd_log,
    "report": cmd_report, "status": cmd_status, "gpu": cmd_gpu, "ane": cmd_ane, "compare": cmd_compare, "check": cmd_check, "snapshot": cmd_snapshot,
    "diff": cmd_diff, "screenshot": cmd_screenshot, "show": cmd_show, "coverage": cmd_coverage, "demo": cmd_demo, "privacy-demo": cmd_privacy_demo, "mic-standard": cmd_mic_standard, "clocks": cmd_clocks, "subsys": cmd_subsys, "services": cmd_services, "summary": cmd_summary, "get": cmd_get,
    "set": cmd_set, "watch": cmd_watch, "fan": cmd_fan, "fan-guard": cmd_fan_guard,
    "haptic": cmd_haptic, "display": cmd_display, "kbd": cmd_kbd, "audio": cmd_audio,
    "journal": cmd_journal, "restore": cmd_restore, "tui": cmd_tui, "log-path": cmd_log_path,
    "panic-log": cmd_panic_log,
    "dj-check": cmd_dj_check,
    "irq-watch": cmd_irq_watch,
    "suite": cmd_suite,
    "gate": cmd_gate,
}


DOCUMENT_COMMANDS = ("panic-log", "privacy-demo", "mic-standard", "status", "check", "snapshot", "diff", "report", "gpu", "ane", "compare", "clocks", "services", "show", "coverage", "irq-watch", "suite", "gate")
GLOBAL_FLAGS = ("--json", "--allow-unknown", "--dry-run")


def hoist_globals(argv):
    """Let the global options appear after the subcommand too
    (`aurora-diag list --json`)."""
    front, rest = [], []
    it = iter(argv)
    for a in it:
        if a in GLOBAL_FLAGS:
            front.append(a)
        elif a == "--log":
            front += [a, next(it, "")]
        elif a.startswith("--log="):
            front.append(a)
        else:
            rest.append(a)
    return front + rest


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    p = parser()
    args = p.parse_args(hoist_globals(argv))
    if args.cmd == "irq-watch":
        from .interrupts import validate
        try:
            validate(args.interval, args.samples)
        except ValueError as e:
            p.error(str(e))
    if not args.cmd:
        args.cmd = "summary"
        args.cat = args.source = args.grep = None
    if args.cmd == "dj-check" and not args.log:
        args.log = os.devnull  # dj-check writes only its report
    # Commands that print one JSON document keep stdout for that document;
    # their events still go to the log file.
    log.setup(stdout_json=args.json and args.cmd not in DOCUMENT_COMMANDS, path=args.log)
    m = Machine()
    log.event("start", version=__version__, cmd=args.cmd, argv=sys.argv[1:], board=m.board, euid=os.geteuid())
    try:
        rc = COMMANDS[args.cmd](args, m)
    except control.Refused as e:
        log.event("error", cmd=args.cmd, error=str(e))
        if not args.json:
            print("aurora-diag: %s" % e, file=sys.stderr)
        return 2
    except PermissionError as e:
        log.event("error", cmd=args.cmd, error=str(e))
        print("aurora-diag: %s (changes need root)" % e, file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0
    except (ValueError, OSError) as e:
        if args.cmd in ("diff", "check", "suite"):
            print("aurora-diag: %s" % e, file=sys.stderr)
            return 2
        raise
    return rc or 0
