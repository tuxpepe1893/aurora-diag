# SPDX-License-Identifier: MIT
"""dj-check helpers: redaction, pw-top parsing, the ADT reader, the verdict."""

import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import tarfile
import sys
import tempfile
import unittest
import unittest.mock
from unittest import mock
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from aurora_diag import audio, djcheck, services  # noqa: E402


def adt_node(props, children=()):
    out = struct.pack("<II", len(props), len(children))
    for k, v in props.items():
        out += k.encode().ljust(32, b"\0") + struct.pack("<I", len(v)) + v + b"\0" * ((4 - len(v) % 4) % 4)
    for c in children:
        out += c
    return out


class Redaction(unittest.TestCase):
    def test_names_hosts_addresses(self):
        r = djcheck.Redactor(["dj"], ["dj-mbp"], ["C02ABCDEF"])
        t = r("dj-mbp speakersafetyd[1]: user dj home /home/dj/x mac aa:bb:cc:dd:ee:ff ip 192.168.1.20 "
              "serial C02ABCDEF raop_sink.Djs-iMac.local.192.168.1.3.7000 /run/user/1000/bus")
        for leak in ("dj-mbp", " dj ", "/home/dj", "aa:bb", "192.168", "C02ABCDEF", "Djs-iMac", "/run/user/1000"):
            self.assertNotIn(leak, t)
        self.assertIn("<host>", t)
        self.assertIn("speakersafetyd", t)
        self.assertNotIn("017d60b8", r('{"unit_id": "017d60b8840af2880379094cf29c852015043228dbd6352584faf7a4846a26d1"}'))

    def test_keeps_words_that_contain_a_name(self):
        r = djcheck.Redactor(["dj"], [], [])
        self.assertEqual(r("aurora-diag dj-check djx"), "aurora-diag dj-check djx")


class PwTop(unittest.TestCase):
    TOP = """S   ID  QUANT   RATE    WAIT    BUSY   W/Q   B/Q  ERR FORMAT           NAME
R   35    512  48000 949.0us   2.4us  0.09  0.00    4   S24_32 4 48000 sgv2.speaker.j413
R   42      0      0   0.7us   2.1us  0.00  0.00    1    F32P 12 48000  + alsa_output.platform-sound.RawSpeakers
R   42      0      0   0.7us   2.1us  0.00  0.00    3    F32P 12 48000  + alsa_output.platform-sound.RawSpeakers
S   98      0      0    ---     ---   ---   ---     0                  raop_sink.Living-Room.local.10.0.0.2.7000
S   85      0      0    ---     ---   ---   ---     0                  Midi-Bridge
"""

    def test_filter_and_errors(self):
        lines = djcheck.audio_top(self.TOP)
        self.assertEqual(len(lines), 4)
        self.assertFalse(any("raop" in x for x in lines))
        self.assertEqual(djcheck.top_errors(lines),
                         [("alsa_output.platform-sound.RawSpeakers", 3), ("sgv2.speaker.j413", 4)])


class Adt(unittest.TestCase):
    def test_acoustic_id(self):
        audio = adt_node({"name": b"audio\0", "acoustic-id": struct.pack("<I", 13), "speaker-thiele-small": b"x" * 8})
        arm = adt_node({"name": b"arm-io\0"}, [audio])
        root = adt_node({"name": b"device-tree\0", "target-type": b"J414s\0"}, [arm])
        node, end = djcheck.adt_parse(root)
        self.assertEqual(end, len(root))
        self.assertEqual(node["children"][0]["children"][0]["props"]["acoustic-id"], struct.pack("<I", 13))
        with self.assertRaises(ValueError):
            djcheck.adt_parse(root[:20])


class Verdict(unittest.TestCase):
    def test_levels(self):
        row = lambda g, s: {"group": g, "check": "x", "status": s, "detail": ""}  # noqa: E731
        self.assertEqual(djcheck.verdict([row("A speaker fix", "PASS"), row("B speaker info", "INFO")]), "PASS")
        self.assertEqual(djcheck.verdict([row("A speaker fix", "FAIL")]), "FAIL")
        self.assertEqual(djcheck.verdict([row("D Wi-Fi", "WARN")]), "WARN")
        self.assertEqual(djcheck.verdict([row("B speaker info", "FAIL")]), "PASS")


class LinuxAurora(unittest.TestCase):
    def test_compares_the_whole_version(self):
        for version, result in (("7.3.0.aurora1-26", "FAIL"), ("7.3.0.aurora1-27", "PASS"),
                                # Omarchy's own builds count up the aurora number.
                                ("7.2.11.aurora16-1", "FAIL"), ("7.3.0.aurora18-2", "PASS"),
                                ("7.4.0.aurora2-1", "PASS")):
            pacman = {"-Q": "linux-aurora %s\n" % version, "-Qoq": "linux-aurora\nlinux-aurora-headers\n"}
            c = djcheck.Check(None, str, "arch")
            with self.subTest(version), \
                 mock.patch.object(djcheck, "run", lambda cmd, *a, **kw: (0, pacman.get(cmd[1], ""))):
                c.kernel()
                self.assertEqual(djcheck.verdict(c.rows), result)


class Tone(unittest.TestCase):
    def test_tone_level(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.wav")
            djcheck.tone_file(p)
            with wave.open(p) as w:
                self.assertEqual((w.getnchannels(), w.getframerate()), (2, 48000))
                self.assertAlmostEqual(w.getnframes() / 48000, 16, places=1)
                data = w.readframes(w.getnframes())
            peak = max(abs(v) for v in struct.unpack("<%dh" % (len(data) // 2), data))
            self.assertLessEqual(peak, int(32767 * 0.25) + 1)


class Listening(unittest.TestCase):
    """The one step that makes a sound. No command runs here: `run` only takes notes."""

    V2 = {"v2": "active", "speakersafetyd": "inactive", "service": "inactive", "k114": "inactive", "v2_graph": "pass"}

    def listen(self, *states, answer="y"):
        """The step while the daemons go through these states; the last one stays. Returns (tones played, prompts, rows)."""
        chk = djcheck.Check({"name": "someone", "uid": 1000, "session": True}, lambda s: s, "arch")
        states, ran, tty = list(states), [], unittest.mock.Mock()
        tty.readline.return_value = answer + "\n"
        with unittest.mock.patch.object(services, "speakerguardd", side_effect=lambda: states.pop(0) if states[1:] else states[0]), \
             unittest.mock.patch.object(djcheck, "run", side_effect=lambda cmd, *a, **k: (ran.append(cmd[0]), (0, ""))[1]), \
             unittest.mock.patch.object(djcheck, "tone_file", lambda p: open(p, "w").close()):
            djcheck.listening(chk, tty)
        self.assertLessEqual(set(ran), {"pw-play", "pw-top", "journalctl"})
        said = "".join(c.args[0] for c in tty.write.call_args_list)
        return ran.count("pw-play"), said.count("Play the test tone now?"), {r["check"]: (r["status"], r["detail"]) for r in chk.rows}

    def test_plays_only_while_a_daemon_protects_the_speakers(self):
        self.assertEqual(self.listen(self.V2)[:2], (3, 1))
        self.assertEqual(self.listen(self.V2, answer="n")[:2], (0, 1))
        legacy = dict(self.V2, v2="inactive", v2_graph=None)
        self.assertEqual(self.listen(dict(legacy, speakersafetyd="active"))[:2], (3, 1))
        self.assertEqual(self.listen(dict(legacy, service="active", armed=1, hottest_coil_C=50.0, state_age_s=0.4))[:2], (3, 1))
        for bad in (dict(speakersafetyd="active"), dict(service="active"), dict(k114="active"), dict(speakersafetyd="activating"),
                    dict(v2="failed"), dict(v2="activating"), dict(v2="inactive"), dict(v2=None), dict(v2_graph="fail"),
                    dict(v2_graph=None), dict(v2_steps={"selfcheck": "failed"}), dict(legacy, service="active"),
                    dict(legacy, service="active", armed=1, hottest_coil_C=50.0, state_age_s=60),
                    dict(v2="inactive", has_speaker=False)):
            with self.subTest(bad=bad):
                sg = dict(self.V2, **bad)
                played, asked, rows = self.listen(sg)
                self.assertEqual((played, asked), (0, 0))
                self.assertEqual(rows, {"listening step": (djcheck.SKIP, "nothing played: " + services.speaker_verdict(sg)[1])})

    def test_a_daemon_that_fails_in_the_meantime_stops_it(self):
        dead = dict(self.V2, v2="failed")
        played, asked, rows = self.listen(self.V2, dead)
        self.assertEqual((played, asked, list(rows)), (0, 1, ["listening step"]))
        played, _, rows = self.listen(self.V2, self.V2, dead)
        self.assertEqual((played, rows["test tone"]), (1, (djcheck.WARN, "stopped after 1 of 3: speakerguardd v2 failed")))


class Report(unittest.TestCase):
    """The report is created by root, maybe in the tester's home."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.tmp.name, "aurora-dj-check-20261123-120000")

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_files_mode_0600(self):
        b = djcheck.write_report(self.base, {"txt": "report", "json": "{}"}, uid=os.getuid())
        self.assertEqual(b, self.base)
        for ext, data in (("txt", "report"), ("json", "{}")):
            p = "%s.%s" % (b, ext)
            st = os.lstat(p)
            self.assertTrue(stat.S_ISREG(st.st_mode))
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
            self.assertEqual(st.st_uid, os.getuid())
            with open(p) as f:
                self.assertEqual(f.read(), data)

    def test_a_planted_symlink_or_file_is_left_alone(self):
        target = os.path.join(self.tmp.name, "target")
        with open(target, "w") as f:
            f.write("keep")
        os.symlink(target, self.base + ".txt")
        with open(self.base + "-2.json", "w") as f:
            f.write("keep")
        b = djcheck.write_report(self.base, {"txt": "report", "json": "{}"})
        self.assertEqual(b, self.base + "-3")
        with open(target) as f:
            self.assertEqual(f.read(), "keep")
        with open(self.base + "-2.json") as f:
            self.assertEqual(f.read(), "keep")
        self.assertTrue(os.path.islink(self.base + ".txt"))
        self.assertFalse(os.path.exists(self.base + ".json"))
        self.assertFalse(os.path.exists(self.base + "-2.txt"))
        self.assertEqual(stat.S_IMODE(os.lstat(b + ".txt").st_mode), 0o600)


class OneLiner(unittest.TestCase):
    """dj-check.sh checks the download and extracts a verified root-owned copy."""

    def setUp(self):
        self.sh, tar, sha256sum = map(shutil.which, ("sh", "tar", "sha256sum"))
        if not (self.sh and tar and sha256sum):
            self.skipTest("needs sh, tar, and sha256sum")
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = self.tmp.name
        bindir, self.log = os.path.join(t, "bin"), os.path.join(t, "log")
        self.bin = Path(bindir)
        os.makedirs(bindir)
        tgz = os.path.join(t, "release.tar.gz")
        with tarfile.open(tgz, "w:gz") as tf:
            data = b"#!/bin/sh\n"
            ti = tarfile.TarInfo("aurora-diag-release/bin/aurora-diag")
            ti.size, ti.mode = len(data), 0o755
            tf.addfile(ti, io.BytesIO(data))
        # Stubs: sudo marks what runs under it; nothing reaches the network.
        stubs = {
            "id": 'echo 1000',
            "sudo": 'echo sudo >> "$LOG"; FAKE_ROOT=1 exec "$@"',
            "curl": 'echo "curl root=${FAKE_ROOT:-0} $2" >> "$LOG"; cp "$TGZ" "$4"',
            "wget": 'echo "wget root=${FAKE_ROOT:-0} $3" >> "$LOG"; cp "$TGZ" "$2"',
            "sha256sum": 'echo "sha256sum root=${FAKE_ROOT:-0}" >> "$LOG"; exec %s "$@"' % sha256sum,
            "tar": 'echo "tar root=${FAKE_ROOT:-0}" >> "$LOG"; exec %s "$@"' % tar,
            "python3": 'echo "python root=${FAKE_ROOT:-0} $*" >> "$LOG"; test -f "$2"',
        }
        for name, body in stubs.items():
            with open(os.path.join(bindir, name), "w") as f:
                f.write("#!%s\n%s\n" % (self.sh, body))
            os.chmod(os.path.join(bindir, name), 0o755)
        for name in ("sh", "cat", "cp", "gzip", "mktemp", "rm"):
            self.bin.joinpath(name).symlink_to(shutil.which(name))
        open(self.log, "w").close()
        self.env = {"PATH": bindir, "LOG": self.log, "TGZ": tgz, "TMPDIR": t}
        self.launcher = Path(HERE).parent.joinpath("dj-check.sh").read_text()
        self.digest = hashlib.sha256(Path(tgz).read_bytes()).hexdigest()

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args, digest):
        script, replaced = re.subn(r"^SHA256=[0-9a-f]{64}$", f"SHA256={digest}", self.launcher, flags=re.M)
        self.assertEqual(replaced, 1)
        return subprocess.run([self.sh, "-c", script, "dj-check.sh", *args],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def ran(self):
        with open(self.log) as f:
            return f.read().splitlines()

    def test_verifies_before_sudo_and_again_before_extraction(self):
        r = self.run_script("--no-listen", digest=self.digest)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.ran()
        self.assertRegex(lines[0], r"^curl root=0 https://codeload\.github\.com/aurora-silicon/aurora-diag/tar\.gz/[0-9a-f]{40}$")
        self.assertEqual(lines[1:5], ["sha256sum root=0", "sudo", "sha256sum root=1", "tar root=1"])
        self.assertTrue(lines[-1].startswith("python root=1 -I "), lines)
        self.assertTrue(lines[-1].endswith("/bin/aurora-diag dj-check --no-listen"), lines)
        # Unpacked under a fixed /tmp template, not the caller's TMPDIR, and
        # gone afterwards.
        script = lines[-1].split()[3]
        self.assertTrue(script.startswith("/tmp/aurora-diag."), script)
        self.assertFalse(os.path.exists(os.path.dirname(os.path.dirname(script))))
        self.assertEqual(sorted(os.listdir(self.t)), ["bin", "log", "release.tar.gz"])

    def test_refuses_a_mismatched_archive_before_sudo(self):
        r = self.run_script(digest="0" * 64)
        self.assertEqual(r.returncode, 1)
        self.assertIn("failed SHA-256 verification", r.stderr)
        lines = self.ran()
        self.assertTrue(lines[0].startswith("curl root=0 "), lines)
        self.assertEqual(lines[1:], ["sha256sum root=0"])
        self.assertEqual(sorted(os.listdir(self.t)), ["bin", "log", "release.tar.gz"])

    def test_wget_uses_the_same_verification_path(self):
        self.bin.joinpath("curl").unlink()
        result = self.run_script("--no-listen", digest=self.digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.ran()
        self.assertRegex(lines[0], r"^wget root=0 https://codeload\.github\.com/aurora-silicon/aurora-diag/tar\.gz/[0-9a-f]{40}$")
        self.assertEqual(lines[1:5], ["sha256sum root=0", "sudo", "sha256sum root=1", "tar root=1"])


REAL_GATES = djcheck.GATES


class GatePath(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.gates = []
        for name in ("unit", "package"):
            gate = os.path.join(d.name, name, "speakerguardd-gate")
            os.mkdir(os.path.dirname(gate))
            with open(gate, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(gate, 0o755)
            self.gates.append(gate)
        p = unittest.mock.patch.object(djcheck, "GATES", (os.path.join(d.name, "nowhere"), self.gates[1]))
        p.start()
        self.addCleanup(p.stop)

    def gate(self, path):
        """gate_path() when the unit's ExecCondition= names path (None: a masked or absent unit)."""
        show = "ExecCondition=" + ("{ path=%s ; argv[]=%s v2 ; ignore_errors=no ; pid=0 }" % (path, path) if path else "")
        with unittest.mock.patch.object(djcheck, "out", return_value=show):
            return djcheck.gate_path()

    def test_the_unit_names_the_gate(self):
        self.assertEqual(self.gate(self.gates[0]), self.gates[0])

    def test_a_masked_unit_names_none(self):
        self.assertEqual(self.gate(None), self.gates[1])
        os.unlink(self.gates[1])
        self.assertIsNone(self.gate(None))

    def test_a_masked_unit_on_each_distribution(self):
        for path in ("/usr/libexec/speakerguardd-v2/speakerguardd-gate", "/usr/lib/speakerguardd-v2/speakerguardd-gate"):
            with unittest.mock.patch.object(djcheck, "GATES", REAL_GATES), \
                 unittest.mock.patch.object(djcheck.os, "access", lambda p, mode: p == path):
                self.assertEqual(self.gate(None), path)

    def test_speaker_info_asks_that_gate(self):
        c = djcheck.Check(None, lambda s: s, "rpm")
        c.pk = unittest.mock.Mock()
        c.pk.version.return_value = None
        c.state_dirs = c.pipewire = c.journals = lambda g: None
        for gate, want in ((self.gates[0], "v2 may run"), (None, "not found")):
            with unittest.mock.patch.object(djcheck, "gate_path", return_value=gate), \
                 unittest.mock.patch.object(djcheck, "adt_audio", return_value=(None, "no ADT")), \
                 unittest.mock.patch.object(djcheck, "run", return_value=(0, "v2 may run\n")) as run:
                c.speaker_info()
            self.assertEqual([call.args[0][:2] for call in run.call_args_list], [[gate, "explain"]] if gate else [])
            self.assertEqual([r["detail"] for r in c.rows if r["check"] == "speakerguardd-gate"][-1], want)


class SpeakerOwnerVerdict(unittest.TestCase):
    """speakerguardd v2 is the published default; legacy daemons warn."""

    def _run_group_a(self, unit_states, kmsg, owner_log="", pcm_status="state: RUNNING\n"):
        from unittest import mock
        checker = djcheck.Check("tester", lambda s: s, "rpm")
        checker.sense_pcm = lambda: {"id": "AppleJ316", "card": 0, "dev": 2, "pcm": "hw:0,2",
                                     "wants": [djcheck.V2]}
        checker.avc = lambda g: None
        checker.pk = mock.Mock()
        checker.pk.version.return_value = None

        def fake_unit_state(u):
            return unit_states.get(u, {"ActiveState": "inactive", "SubState": "dead", "NRestarts": "0"})

        def fake_out(cmd, timeout=15):
            if cmd[0] == "journalctl" and "-k" in cmd:
                return kmsg
            if cmd[0] == "journalctl" and "-u" in cmd:
                return owner_log
            return ""

        def fake_read(path, binary=False):
            if path.endswith("/status"):
                return pcm_status
            return None

        sg = {key: fake_unit_state(unit + ".service")["ActiveState"] for unit, (key, _) in audio.DAEMONS.items()}
        with unittest.mock.patch.object(djcheck, "unit_state", side_effect=fake_unit_state), \
             unittest.mock.patch.object(djcheck.services, "speakerguardd", return_value=sg), \
             unittest.mock.patch.object(djcheck, "out", side_effect=fake_out), \
             unittest.mock.patch.object(djcheck, "read", side_effect=fake_read):
            checker.speaker_fix()
        return {r["check"]: (r["status"], r["detail"]) for r in checker.rows}

    def test_v2_passes(self):
        rows = self._run_group_a(
            {djcheck.V2: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}},
            "macaudio: Speaker protection granted",
        )
        self.assertEqual(rows["protection daemon active"][0], djcheck.PASS)
        self.assertIn("speakerguardd v2 active", rows["protection daemon active"][1])
        self.assertEqual(rows["sense PCM open"][0], djcheck.PASS)
        self.assertEqual(rows["speakers unlocked (v2 lease)"][0], djcheck.PASS)

    def test_v2_idle_ready_passes(self):
        rows = self._run_group_a(
            {djcheck.V2: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}},
            "snd-soc-macaudio sound: Speaker protection withdrawn: released by the owner",
            owner_log=(
                "[   12.0] speakerguardd: protection granted\n"
                "[   18.0] speakerguardd: nothing plays: protection released, granted again when a stream starts\n"
                "[   18.0] speakerguardd: protection ready: every check holds; the protect stage idles until a stream starts\n"
            ),
            pcm_status="closed\n",
        )
        self.assertEqual(rows["sense PCM open"][0], djcheck.PASS)
        self.assertIn("idle", rows["sense PCM open"][1])
        self.assertEqual(rows["speakers unlocked (v2 lease)"][0], djcheck.PASS)
        self.assertIn("idle", rows["speakers unlocked (v2 lease)"][1])

    def test_v2_revoked_still_fails(self):
        rows = self._run_group_a(
            {djcheck.V2: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}},
            "snd-soc-macaudio sound: Speaker protection revoked: heartbeat missed",
            owner_log="[   18.0] speakerguardd: protection ready: every check holds; the protect stage idles until a stream starts\n",
            pcm_status="closed\n",
        )
        self.assertEqual(rows["speakers unlocked (v2 lease)"][0], djcheck.FAIL)

    def test_v2_not_granting_still_fails(self):
        rows = self._run_group_a(
            {djcheck.V2: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}},
            "snd-soc-macaudio sound: Speaker protection withdrawn: released by the owner",
            owner_log=(
                "[   12.0] speakerguardd: protection ready: every check holds; the protect stage idles until a stream starts\n"
                "[   20.0] speakerguardd: not granting: wiring mismatch\n"
            ),
            pcm_status="closed\n",
        )
        self.assertEqual(rows["sense PCM open"][0], djcheck.FAIL)
        self.assertEqual(rows["speakers unlocked (v2 lease)"][0], djcheck.FAIL)

    def test_legacy_speakersafetyd_warns(self):
        rows = self._run_group_a(
            {"speakersafetyd.service": {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}},
            "macaudio: Speaker volumes unlocked",
        )
        self.assertEqual(rows["protection daemon active"][0], djcheck.WARN)
        self.assertIn("legacy", rows["protection daemon active"][1])

    def test_multiple_active_fail(self):
        rows = self._run_group_a(
            {
                djcheck.V2: {"ActiveState": "active", "SubState": "running", "NRestarts": "0"},
                "speakersafetyd.service": {"ActiveState": "active", "SubState": "running", "NRestarts": "0"},
            },
            "macaudio: Speaker protection granted",
        )
        self.assertEqual(rows["protection daemon active"][0], djcheck.FAIL)
        self.assertIn("only one", rows["protection daemon active"][1])



class TestJournalsFallback(unittest.TestCase):
    def test_journals_malformed_json_falls_back_without_unbound_local(self):
        c = djcheck.Check(None, lambda s: s, "rpm")
        text_boots = (
            " -2 11111111111111111111111111111111 Mon 2026-12-14 16:00:00 EST\n"
            " -1 22222222222222222222222222222222 Mon 2026-12-14 17:00:00 EST\n"
            "  0 33333333333333333333333333333333 Mon 2026-12-14 19:00:00 EST\n"
        )

        def fake_run(cmd, timeout=60, **kw):
            if cmd[:4] == ["journalctl", "--list-boots", "--no-pager", "-o"]:
                return 0, "Journal file ... is truncated, ignoring file.\n[]"
            return 0, ""

        def fake_out(cmd, timeout=60, **kw):
            if cmd[:3] == ["journalctl", "--list-boots", "--no-pager"]:
                return text_boots
            return ""

        with unittest.mock.patch.object(djcheck, "run", side_effect=fake_run), \
             unittest.mock.patch.object(djcheck, "out", side_effect=fake_out):
            c.journals("B speaker info")

        rows = {r["check"]: (r["status"], r["detail"]) for r in c.rows}
        self.assertIn("boots in the journal", rows)
        self.assertEqual(rows["boots in the journal"][0], djcheck.INFO)
        self.assertIn("3 listed", rows["boots in the journal"][1])

if __name__ == "__main__":
    unittest.main()
