# SPDX-License-Identifier: MIT
"""One verdict on what protects the speakers: `status`, `check`, `suite audio`,
the audio page, the demo list and `dj-check` say the same, from what systemctl
reports up."""

import itertools
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

from test_aurora_diag import Base, build, w  # noqa: E402
from aurora_diag import audio, check, cli, demos, djcheck, privacy, sections, services, status, suite, sysfs  # noqa: E402
from aurora_diag.machine import Machine  # noqa: E402

LIMIT = "the kernel's own limit holds the speakers"


def unit(active="inactive", load="loaded", wanted="multi-user.target", result="success", file_state="enabled"):
    return {"LoadState": load, "ActiveState": active, "WantedBy": wanted, "Result": result, "UnitFileState": file_state}


ABSENT = unit(load="not-found", wanted="", file_state="")
MASKED = unit(load="masked", file_state="masked")
OFF = unit(wanted="", file_state="disabled")
SKIPPED = unit(result="exec-condition")
STEP = unit(wanted="", file_state="static")
GONE = unit("failed", load="not-found", wanted="", file_state="")  # failed, then its package was removed
RUNS, FAILED, STARTS, STOPS = unit("active"), unit("failed", result="exit-code"), unit("activating"), unit("deactivating")


def units(v2=ABSENT, safetyd=ABSENT, old=ABSENT, k114=ABSENT, **steps):
    """steps: the units that v2 requires. They have no [Install] of their own that counts."""
    return dict({"speakerguardd-v2-" + s: steps.get(s, ABSENT if v2 is ABSENT else STEP) for s in audio.V2_STEPS},
                **{"speakerguardd-v2": v2, "speakersafetyd": safetyd, "speakerguardd": old, "speakerguardd-k114": k114})


# what runs, the units, v2's graph (a result, "unreadable" or no file), the verdict, words in it
TABLE = [
    ("v2", units(RUNS), "pass", "ok", ["v2 active", "graph pass"]),
    ("v2, not root", units(RUNS), "unreadable", "ok", ["v2 active", "graph unreadable (needs root)"]),
    ("v2, no graph file", units(RUNS), None, "ok", ["v2 active", "graph not reported"]),
    ("v2 without its graph", units(RUNS), "fail", "warn", ["v2 active", "graph fail"]),
    ("v2, graph not decided", units(RUNS), "pending", "warn", ["v2 active", "graph pending"]),
    ("v2, graph off", units(RUNS), "off", "warn", ["v2 active", "graph off"]),
    ("v2 after a failed opt-out", units(RUNS, FAILED), "pass", "ok", ["v2 active", "speakersafetyd failed"]),
    ("opt-out", units(MASKED, RUNS), None, "ok", ["speakersafetyd active"]),
    ("opt-out failed", units(MASKED, FAILED), None, "fail", ["speakersafetyd failed"]),
    ("speakersafetyd beside a failed v2", units(FAILED, RUNS), None, "warn", ["v2 failed", "speakersafetyd active"]),
    ("v2 failed", units(FAILED), None, "fail", ["v2 failed"]),
    # systemd drops that start of v2 then, and v2 itself only reads "inactive".
    ("provisioning failed", units(unit(), provision=FAILED), "fail", "fail",
     ["speakerguardd-v2-provision failed, and speakerguardd v2 requires it", LIMIT, "journalctl"]),
    ("self-check failed", units(unit(), selfcheck=FAILED), "fail", "fail", ["speakerguardd-v2-selfcheck failed", LIMIT, "journalctl"]),
    ("switch test failed", units(unit(), switchtest=FAILED), "fail", "fail", ["speakerguardd-v2-switchtest failed", LIMIT, "journalctl"]),
    ("self-check failed, 0.1 too", units(unit(), old=FAILED, selfcheck=FAILED), None, "fail",
     ["0.1 failed", "speakerguardd-v2-selfcheck failed"]),
    ("speakersafetyd beside a failed self-check", units(unit(), RUNS, selfcheck=FAILED), None, "warn",
     ["speakersafetyd active", "speakerguardd-v2-selfcheck failed"]),
    ("v2 beside a failed self-check", units(RUNS, selfcheck=FAILED), "pass", "warn", ["v2 active", "speakerguardd-v2-selfcheck failed"]),
    ("v2 beside a self-check that was removed", units(RUNS, selfcheck=GONE), "pass", "warn", ["v2 active", "speakerguardd-v2-selfcheck failed"]),
    ("speakersafetyd after v2 was removed", units(ABSENT, RUNS, selfcheck=GONE), None, "ok", ["speakersafetyd active"]),
    ("v2 and speakersafetyd", units(RUNS, RUNS), "pass", "fail", ["v2 active", "speakersafetyd active", "only one"]),
    ("v2 and 0.1", units(RUNS, old=RUNS), "pass", "fail", ["v2 active", "0.1 active", "only one"]),
    ("v2 starts or restarts", units(STARTS), None, "warn", ["v2 activating"]),
    ("v2 stops", units(STOPS), None, "warn", ["v2 deactivating"]),
    ("speakersafetyd starts beside v2", units(RUNS, STARTS), "pass", "warn", ["v2 active", "speakersafetyd activating"]),
    # Omarchy: 0.1 on the J700, where a condition stops speakersafetyd, and speakersafetyd on the others.
    ("0.1", units(ABSENT, SKIPPED, RUNS), None, "ok", ["0.1 active", "armed 1", "hottest coil 52.2 C"]),
    ("0.1 failed", units(ABSENT, SKIPPED, FAILED), None, "fail", ["0.1 failed"]),
    ("0.1 failed, v2 stopped", units(unit(), old=FAILED), None, "fail", ["0.1 failed"]),
    ("0.1 failed, speakersafetyd runs", units(ABSENT, RUNS, FAILED), None, "warn", ["speakersafetyd active", "0.1 failed"]),
    ("0.1 beside a failed v2", units(FAILED, old=RUNS), None, "warn", ["v2 failed", "0.1 active", "hottest coil"]),
    ("0.1 starts", units(old=STARTS), None, "warn", ["0.1 activating"]),
    ("0.1 stopped", units(ABSENT, SKIPPED, unit()), None, "warn",
     ["speakersafetyd skipped by its condition", "0.1 enabled", LIMIT, "journalctl"]),
    ("no profile for speakersafetyd", units(ABSENT, SKIPPED, OFF), None, "warn",
     ["speakersafetyd skipped by its condition", LIMIT, "journalctl"]),
    ("k114", units(SKIPPED, SKIPPED, k114=RUNS), None, "ok", ["speakerguardd-k114 active", "hottest coil 52.2 C"]),
    ("k114 failed", units(SKIPPED, k114=FAILED), None, "fail", ["speakerguardd-k114 failed"]),
    ("v2 and k114", units(RUNS, k114=RUNS), "pass", "fail", ["v2 active", "speakerguardd-k114 active", "only one"]),
    ("skipped by the gate", units(SKIPPED), None, "warn", ["v2 skipped by its condition", LIMIT, "journalctl"]),
    ("skipped, not provisioned", units(unit()), None, "warn", ["v2 enabled", LIMIT, "journalctl"]),
    ("skipped on Arch", units(unit(file_state="disabled")), None, "warn", ["v2 enabled", LIMIT, "journalctl"]),
    ("v2 disabled", units(OFF, MASKED), None, "warn", ["v2 disabled", "speakersafetyd masked", LIMIT]),
    ("v2 masked", units(MASKED), None, "warn", ["v2 masked", LIMIT]),
    ("v2 broken", units(unit(load="bad-setting")), None, "fail", ["v2 bad-setting", LIMIT, "journalctl"]),
    ("v2 not readable", units(unit(load="error")), None, "fail", ["v2 error", LIMIT, "journalctl"]),
    ("nothing installed", units(), None, "fail", ["is installed", LIMIT]),
    ("systemctl says nothing", {}, None, "warn",
     ["v2 unknown", "speakersafetyd unknown", "0.1 unknown", "speakerguardd-k114 unknown"]),
]


class SpeakerVerdict(Base):
    def setUp(self):
        super().setUp()
        build(self.root)
        w(self.root, "/proc/asound/card0/id", "AppleJ316\n")
        w(self.root, "/proc/asound/pcm", "00-00: Speakers : Apple Speakers : playback 1\n")
        self.age = 0.4  # of 0.1's state file, whatever the clock of this machine does
        clock = mock.Mock(time=lambda: os.stat(sysfs.root(audio.SG_STATE)).st_mtime + self.age)
        for p in (mock.patch.object(sysfs, "time", clock),
                  mock.patch("shutil.which", side_effect=lambda c, *a, **k: "/usr/bin/" + c),
                  mock.patch("subprocess.run", side_effect=self.run_command),
                  mock.patch.object(sections, "_desktop_user", lambda: None)):
            p.start()
            self.addCleanup(p.stop)

    def run_command(self, cmd, **kw):
        """`systemctl show` as systemd answers it: only the properties asked for."""
        out = ""
        if cmd[:2] == ["systemctl", "show"]:
            props = cmd[cmd.index("-p") + 1].split(",")
            out = "\n\n".join("\n".join("%s=%s" % (k, v) for k, v in dict(self.units[n[:-8]], Id=n).items() if k in props)
                              for n in cmd if n[:-8] in self.units)
        return subprocess.CompletedProcess(cmd, 0 if out else 1, stdout=out, stderr="")

    def set_state(self, state, graph=None):
        self.units = state
        path = os.path.join(self.root, audio.SGV2_GRAPH.lstrip("/"))
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        if graph == "unreadable":
            os.makedirs(path)  # open() fails for root as well
        elif graph:
            w(self.root, audio.SGV2_GRAPH, "result=%s\n" % graph)

    def views(self):
        """(command, level, text) as each one shows the verdict."""
        row = next(r for r in status.services_rows() if r["unit"] == "speaker protection")
        yield "status", row["level"], row["detail"]
        page = sections.audio_section()
        prot = next(i for i in page["items"] if i["key"] == "speakerguardd")
        self.assertEqual(prot["level"], "absent" if page["level"] == "off" else page["level"])
        yield "audio page", page["level"], prot["detail"]
        row, = check.run(Machine(), only="speaker protection", api=False, secs={})["checks"]
        yield "check", row["level"], row["reason"]
        doc = suite.run_suites(Machine(), names=["audio"], redactor=privacy.Redactor([], [], [], [], uuids=True))
        row = next(r for r in doc["suites"]["audio"]["checks"] if r["name"] == "audio.speakerguardd_v2")
        cell = doc["cells"]["speakers"]
        self.assertEqual((cell["status"], cell["summary"]), (row["level"], row["reason"]))
        yield "suite", row["level"], row["reason"]
        level, text = demos.get("speakers").probe()
        self.assertTrue(text.endswith(" (read only, nothing plays)"), text)
        text = text.removesuffix(" (read only, nothing plays)")
        writer = any(self.units.get(d, {}).get("ActiveState") == "active" for d in ("speakerguardd", "speakerguardd-k114"))
        self.assertEqual("live" in text, writer and bool(sysfs.read(audio.SG_STATE)) and self.age == 0.4, text)
        yield "demo list", level, text.removesuffix("; live model readable")

    def assert_views(self, name, level, words):
        texts = set()
        for view, got, text in self.views():
            with self.subTest(state=name, view=view):
                want = {"check": {"ok": "pass", "off": "skip"}, "suite": {"ok": "pass", "off": "skip"},
                        "demo list": {"off": "absent"}}.get(view, {}).get(level, level)
                self.assertEqual(got, want, text)
                for word in words:
                    self.assertIn(word, text)
                for word in {LIMIT, "journalctl"} - set(words):
                    self.assertNotIn(word, text)
                texts.add(text)
        self.assertEqual(len(texts), 1, texts)

    def dj_check(self):
        c = djcheck.Check(None, lambda s: s, "arch")
        c.pk = mock.Mock()
        c.pk.version.return_value = None
        c.sense_pcm = lambda: {"id": "AppleJ316", "card": 0, "dev": 2, "pcm": "hw:0,2", "wants": []}
        c.avc = lambda g: None
        with mock.patch.object(djcheck, "unit_state", side_effect=lambda u: self.units.get(u[:-8], {})), \
             mock.patch.object(djcheck, "out", return_value=""), mock.patch.object(djcheck, "read", return_value=None):
            c.speaker_fix()
        for r in c.rows:
            if r["check"] != "protection daemon active":
                self.assertNotRegex(r["detail"], "holds the speakers|floor", "only the verdict says this")
        row, = [r for r in c.rows if r["check"] == "protection daemon active"]
        return row["status"], row["detail"]

    def test_every_command_gives_the_verdict_of_the_table(self):
        for name, state, graph, level, words in TABLE:
            self.set_state(state, graph)
            self.assert_views(name, level, words)

    def test_dj_check_gives_it_too_and_wants_v2(self):
        for name, state, graph, level, words in TABLE:
            self.set_state(state, graph)
            runs = [d for d, u in state.items() if u["ActiveState"] == "active"]
            want = {"ok": djcheck.PASS, "warn": djcheck.WARN, "fail": djcheck.FAIL}[level] if runs else djcheck.FAIL
            legacy = level == "ok" and runs != ["speakerguardd-v2"]
            with self.subTest(state=name):
                got, text = self.dj_check()
                self.assertEqual(got, djcheck.WARN if legacy else want, text)
                self.assertEqual("legacy" in text, legacy, text)
                self.assertIn(services.speaker_verdict(services.speakerguardd())[1], text)
                # The listening step plays a real tone.
                plays = level == "ok" and (runs != ["speakerguardd-v2"] or graph == "pass")
                self.assertEqual(djcheck.tone_refusal() is None, plays, text)

    def test_no_speaker_is_nothing_to_protect(self):
        w(self.root, "/proc/asound/pcm", "00-01: Jack : Headphone Jack : playback 1\n")
        self.set_state(units())
        self.assert_views("no speaker", "off", ["no internal speaker"])
        # The iMac J623: the kernel drives only the headphone jack, which has a card of its own.
        w(self.root, "/proc/device-tree/sound-jack/compatible", "apple,j623-macaudio-jack\0apple,macaudio\0")
        self.assert_views("only the jack", "off", ["no internal speaker"])
        # The Mac mini J773s has the speaker's card too, disabled.
        w(self.root, "/proc/device-tree/sound/compatible", "apple,j773-macaudio\0apple,macaudio\0")
        w(self.root, "/proc/device-tree/sound/status", "disabled\0")
        self.assert_views("speaker disabled", "off", ["no internal speaker"])
        # The device tree names one, but no sound card came up.
        for state in ("okay", "ok", None):
            if state:
                w(self.root, "/proc/device-tree/sound/status", state + "\0")
            else:
                os.unlink(os.path.join(self.root, "proc/device-tree/sound/status"))
            self.assert_views("speaker without a card, status %s" % state, "fail", ["is installed", LIMIT])

    def test_speakerguardd_01_shows_its_model(self):
        self.set_state(units(old=RUNS))
        page = sections.audio_section()
        table = next(t for t in page["tables"] if t["title"].startswith("Speakers"))
        self.assertEqual(table["columns"][:3], ["speaker", "t_coil_C", "t_magnet_C"])
        self.assertEqual([r[:3] for r in table["rows"]], [["Left_Woofer", "51.50", "50.00"], ["Right_Woofer", "52.25", "53.00"]])
        self.assertEqual(page["spark"], 52.25)
        self.assertEqual(page["headline"], "speakerguardd 0.1 active\narmed 1, hottest coil 52.2 C")
        self.assertEqual(page["facts"]["speakers"], ["Left_Woofer", "Right_Woofer"])
        self.assertEqual(page["facts"]["speakerguardd"], "active")
        got = cli.summary(audio.speaker_protection(), Machine())["speaker_protection"]
        self.assertEqual((got["armed"], got["hottest_coil_C"]), (1, 52.25))

    def test_a_daemon_that_writes_no_state_is_not_ok(self):
        """0.1 and k114 write it twice a second once they have the card. The file is only readable for root."""
        path = os.path.join(self.root, audio.SG_STATE.lstrip("/"))
        for name, state in (("speakerguardd 0.1", units(old=RUNS)), ("speakerguardd-k114", units(k114=RUNS))):
            self.set_state(state)
            os.unlink(path)
            self.assert_views(name + ", no file", "warn", [name + " active, state not reported"])
            self.assertTrue(djcheck.tone_refusal())
            w(self.root, audio.SG_STATE, "")
            self.assert_views(name + ", empty file", "warn", [name + " active, state not reported"])
            os.unlink(path)
            os.makedirs(path)  # open() fails for root as well
            self.assert_views(name + ", not root", "ok", [name + " active, state unreadable (needs root)"])
            os.rmdir(path)
            w(self.root, audio.SG_STATE, "")
        os.unlink(path)
        self.set_state(units(ABSENT, RUNS))
        self.assert_views("speakersafetyd writes none", "ok", ["speakersafetyd active"])

    def test_a_daemon_that_no_longer_writes_is_not_ok(self):
        """The file stays after a restart, while 0.1 waits for the card, and when 0.1 hangs or cannot write."""
        path = sysfs.root(audio.SG_STATE)
        for name, state in (("speakerguardd 0.1", units(old=RUNS)), ("speakerguardd-k114", units(k114=RUNS))):
            self.set_state(state)
            self.assertIsNone(djcheck.tone_refusal())
            for self.age, text in ((5.1, "state 5 s old"), (3000, "state 3000 s old"), (-60, "state -60 s old")):
                self.assert_views("%s, %s" % (name, text), "warn", [name + " active, " + text])
                self.assertTrue(djcheck.tone_refusal())
                self.assertIsNone(sections.audio_section()["spark"])
            self.age = 0.4
        # A dashboard capture made with an older version has no age.
        old = {"v2": "inactive", "speakersafetyd": "inactive", "k114": "inactive", "service": "active", "hottest_coil_C": 51.0}
        self.assertEqual(services.speaker_verdict(old), ("warn", "speakerguardd 0.1 active, state not reported"))
        # Without root, only the age can be seen.
        os.unlink(path)
        os.makedirs(path)
        self.assert_views("not root", "ok", ["state unreadable (needs root)"])
        self.age = 3000
        self.assert_views("not root, old", "warn", ["state 3000 s old"])

    def test_a_model_that_nobody_writes_is_not_live(self):
        """0.1 leaves its state file behind when it stops or crashes."""
        for state, headline, fact in (
                (units(old=RUNS), "speakerguardd 0.1 active\narmed 1, hottest coil 52.2 C", "active"),
                (units(k114=RUNS), "speakerguardd-k114 active\narmed 1, hottest coil 52.2 C", "k114 active"),
                (units(old=FAILED), "speakerguardd 0.1 failed", "failed"),
                (units(FAILED), "speakerguardd v2 failed", "v2 failed"),
                (units(ABSENT, FAILED), "speakersafetyd failed", "speakersafetyd failed"),
                (units(ABSENT, RUNS, OFF), "speakersafetyd active", "speakersafetyd active"),
                (units(unit(load="error"), old=OFF), "no speaker protection daemon runs", "inactive")):
            with self.subTest(headline=headline):
                self.set_state(state)
                live = "coil" in headline
                page = sections.audio_section()
                title, = [t["title"] for t in page["tables"] if "speakerguardd model" in t["title"]]
                self.assertEqual("not known to be live" in title, not live)
                # The demo screen shows the first table with this name as its live view.
                self.assertEqual(title.startswith("Speakers"), live)
                self.assertEqual(page["spark"], 52.25 if live else None)
                self.assertEqual((page["headline"], page["facts"]["speakerguardd"]), (headline, fact))
                got = cli.summary(audio.speaker_protection(), Machine())["speaker_protection"]
                self.assertEqual(got["speakerguardd_k114"], state["speakerguardd-k114"]["ActiveState"])

    def test_every_combination_of_states(self):
        """Not only the ones a Mac has shown."""
        states = ("active", "reloading", "inactive", "failed", "activating", "deactivating", None)
        names = dict(audio.DAEMONS.values())
        claimed, good = 0, set()
        for combo in itertools.product(states, repeat=len(names)):
            by = dict(zip(names, combo))
            for start, graph, speaker, step in itertools.product(("enabled", "disabled", "not installed", None), ("pass", "fail", None),
                                                                 (True, False), ("inactive", "failed")):
                sg = dict(by, start=dict.fromkeys(names, start), v2_graph=graph, has_speaker=speaker, armed=1, hottest_coil_C=51.0, state_age_s=0.4,
                          v2_steps={"provision": "inactive", "selfcheck": step})
                level, text = services.speaker_verdict(sg)
                # Nothing that runs, starts, stops or failed is left out, and the limit is never claimed beside it.
                for key, state in by.items():
                    if state != "inactive":
                        self.assertIn("%s %s" % (names[key], state or "unknown"), text, sg)
                broken = step == "failed"
                self.assertEqual("speakerguardd-v2-selfcheck failed" in text, broken, sg)
                stopped = set(combo) == {"inactive"}
                self.assertEqual(LIMIT in text, stopped and (speaker or broken), sg)
                self.assertEqual(level == "off", stopped and not speaker and not broken, sg)
                claimed += LIMIT in text
                if level == "ok":
                    good.update(k for k in by if by[k] == "active")
                    self.assertEqual(combo.count("active"), 1, sg)
                    self.assertLessEqual(set(combo), {"active", "inactive", "failed"} if by["v2"] == "active" else
                                         {"active", "inactive"}, sg)
                    self.assertFalse(broken or by["v2"] == "active" and graph == "fail", sg)
                if combo.count("active") > 1 or (broken or "failed" in combo) and "active" not in combo:
                    self.assertEqual(level, "fail", sg)
        self.assertTrue(claimed)
        self.assertEqual(good, set(names))

    def test_systemctl_that_fails_leaves_the_state_unknown(self):
        self.set_state(units(unit()))
        for broken in (mock.patch("shutil.which", return_value=None),
                       mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("systemctl", 5))):
            with broken:
                level, text = services.speaker_verdict(services.speakerguardd())
            self.assertEqual(level, "warn")
            self.assertIn("speakerguardd v2 unknown", text)


if __name__ == "__main__":
    unittest.main()
