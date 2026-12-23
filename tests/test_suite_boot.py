# SPDX-License-Identifier: MIT
"""Fixture tests for `aurora-diag suite` framework and `boot` health suite."""

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from aurora_diag import cli, privacy, services, status, suite, suites, sysfs
from aurora_diag.machine import Machine
from aurora_diag.suites import boot


def _write(root, rel, content):
    path = os.path.join(root, rel.lstrip("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(path, mode) as f:
        f.write(content)


class SuiteBootTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self._old_root = sysfs.ROOT
        sysfs.ROOT = self.root
        _write(self.root, "/proc/device-tree/compatible", b"apple,j616s\x00apple,t6040\x00apple,arm-platform\x00")
        _write(self.root, "/proc/device-tree/model", b"Apple MacBook Pro (16-inch, M4 Pro)\x00")
        _write(self.root, "/proc/device-tree/serial-number", b"C02TESTSERIAL99\x00")
        _write(self.root, "/proc/sys/kernel/tainted", "0\n")
        _write(self.root, "/sys/fs/selinux/enforce", "1\n")

        probe = mock.patch.object(services, "_run", return_value=(1, ""))
        self.systemd = probe.start()
        self.addCleanup(probe.stop)

    def tearDown(self):
        sysfs.ROOT = self._old_root
        self._tmp.cleanup()

    def _mock_cmd(self, failed_out="", dmesg_out="Linux version 7.3.0-aurora\n",
                  rc_failed=0, rc_dmesg=0, journal_out=None):
        def fake_run(cmd, timeout=5.0, env=None):
            if cmd[0] == "systemctl":
                return rc_failed, failed_out, "", None
            if cmd[0] == "dmesg":
                return rc_dmesg, dmesg_out, "", None
            if cmd[0] == "journalctl":
                if journal_out is not None:
                    return 0, journal_out, "", None
                return rc_dmesg, dmesg_out, "", None
            return None, "", "", "command not found: %s" % cmd[0]
        return fake_run

    READY = ("Id=aurora-gpu-ready.service\nLoadState=loaded\nUnitFileState=enabled\nActiveState=active\n"
             "SubState=exited\nResult=success\nBefore=gdm.service greetd.service\n"
             "After=systemd-udevd.service aurora-vendor-firmware.service\n"
             "ExecMainStartTimestampMonotonic=1000000\nExecMainExitTimestampMonotonic=1500000\n\n"
             "Id=gdm.service\nLoadState=loaded\nExecMainStartTimestampMonotonic=1600000\n")

    def test_gpu_ready_order_and_elapsed_time(self):
        for old, new, level, message in (
            ("", "", "pass", "0.500 s"),
            ("Before=gdm.service", "Before=", "warn", "missing display manager ordering"),
            ("aurora-vendor-firmware.service", "", "warn", "missing After="),
            ("1600000", "1200000", "warn", "started before"),
            ("enabled", "disabled", "pass", "disabled"),
            ("enabled", "masked", "warn", "masked"),
            ("enabled", "masked-runtime", "warn", "masked-runtime"),
            ("enabled\nActiveState=active", "disabled\nActiveState=inactive", "warn", "inactive"),
            ("ActiveState=active", "ActiveState=failed", "fail", "failed"),
            ("LoadState=loaded", "LoadState=not-found", "skip", "not installed"),
        ):
            with self.subTest(new=new):
                self.systemd.side_effect = [(0, self.READY.replace(old, new)), (0, "")]
                got, detail = services.gpu_ready()
                self.assertEqual(got, level)
                self.assertIn(message, detail)

    def test_gpu_ready_timeout_despite_success(self):
        log = "aurora-gpu-ready: timed out after 25s waiting for Apple GPU render node; continuing boot\n"
        self.systemd.side_effect = [(0, self.READY.replace("enabled", "disabled")), (0, log)] * 2
        with mock.patch.object(suite, "run_cmd", side_effect=self._mock_cmd()):
            doc = boot.run(Machine(), {})
        row = next(c for c in doc["checks"] if c["name"] == "boot.gpu_ready")
        self.assertEqual(row["level"], "warn")
        self.assertIn("render node timed out after 25 s", row["reason"])
        self.assertIn("GPU readiness warn", doc["cells"]["boot"]["summary"])
        self.assertIn("-b", self.systemd.call_args.args[0])
        unit = {"unit": services.GPU_READY, "active": "active", "sub": "exited"}
        with mock.patch.object(services, "system_units", return_value=[unit]), \
             mock.patch.object(services, "speakerguardd", return_value={}):
            rows = [r for r in status.services_rows() if r["unit"] == services.GPU_READY]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["level"], "warn")
        self.assertIn("timed out", rows[0]["detail"])

    def test_discovery_finds_boot(self):
        mods = suites.discover()
        names = [m.NAME for m in mods]
        self.assertIn("boot", names)
        self.assertEqual(suites.by_name()["boot"], boot)

    def test_board_id_strips_vendor_prefix(self):
        m = Machine()
        self.assertEqual(suite.board_id(m), "j616s")

    def test_boot_clean_pass(self):
        m = Machine()
        red = privacy.Redactor(["alice"], ["testhost"], ["C02TESTSERIAL99"], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", side_effect=self._mock_cmd()):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        self.assertEqual(doc["schema"], "aurora-diag/suite")
        self.assertEqual(doc["version"], 1)
        self.assertEqual(doc["board"], "j616s")
        self.assertEqual(doc["mode"], "read-only")
        self.assertEqual(doc["result"], "pass")
        self.assertEqual(doc["exit"], 0)
        self.assertEqual(doc["host"], "<host>")
        self.assertTrue(doc["redacted"])
        self.assertEqual(doc["cells"]["boot"]["status"], "pass")
        self.assertEqual(doc["cells"]["boot"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["boot"]["suite"], "boot")

    def test_empty_kernel_log_is_not_a_clean_scan(self):
        for dmesg_rc, journal, level in (
            (1, "", "skip"),
            (0, "BUG: kernel NULL pointer dereference\n", "fail"),
        ):
            with self.subTest(dmesg_rc=dmesg_rc):
                fake = self._mock_cmd(rc_dmesg=dmesg_rc, dmesg_out="", journal_out=journal)
                with mock.patch.object(suite, "run_cmd", side_effect=fake):
                    doc = boot.run(Machine(), {})
                row = next(c for c in doc["checks"] if c["name"] == "boot.oops")
                self.assertEqual(row["level"], level)
                self.assertEqual(doc["details"]["kernel_log"]["readable"], bool(journal))
                self.assertNotIn("oops=0", doc["cells"]["boot"]["summary"])

    def test_boot_failed_units_and_severe_taint_fail(self):
        _write(self.root, "/proc/sys/kernel/tainted", "128\n")  # bit 7: D (BUG/Oops)
        m = Machine()
        red = privacy.Redactor([], ["testhost"], ["C02TESTSERIAL99"], [], uuids=True)
        fake = self._mock_cmd(
            failed_out="foo.service loaded failed failed Foo Daemon\n",
            dmesg_out="BUG: kernel NULL pointer dereference, address: 0000000000000008\n",
        )
        with mock.patch.object(suite, "run_cmd", side_effect=fake):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        self.assertEqual(doc["result"], "fail")
        self.assertEqual(doc["exit"], 2)
        by = {c["name"]: c for c in doc["suites"]["boot"]["checks"]}
        self.assertEqual(by["boot.failed_units"]["level"], "fail")
        self.assertIn("foo.service", by["boot.failed_units"]["reason"])
        self.assertEqual(by["boot.taint"]["level"], "fail")
        self.assertEqual(by["boot.oops"]["level"], "fail")
        self.assertEqual(doc["cells"]["boot"]["hv_state"], "broken")

    def test_boot_permissive_and_oot_taint_warn(self):
        _write(self.root, "/proc/sys/kernel/tainted", "4096\n")  # bit 12: O (out-of-tree)
        _write(self.root, "/sys/fs/selinux/enforce", "0\n")
        _write(self.root, "/etc/selinux/config", "SELINUX=permissive\n")
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", side_effect=self._mock_cmd()):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        self.assertEqual(doc["result"], "warn")
        self.assertEqual(doc["exit"], 1)
        by = {c["name"]: c for c in doc["suites"]["boot"]["checks"]}
        self.assertEqual(by["boot.taint"]["level"], "warn")
        self.assertEqual(by["boot.selinux"]["level"], "warn")
        self.assertEqual(doc["cells"]["boot"]["hv_state"], "partial")

    def test_boot_debian_selinux_without_policy_skips_and_apple_taint4_passes(self):
        _write(self.root, "/proc/sys/kernel/tainted", "4\n")  # S: out-of-spec SMP on Apple silicon
        _write(self.root, "/sys/fs/selinux/enforce", "0\n")  # no policy / no /etc/selinux/config
        m = Machine()
        red = privacy.Redactor([], ["mini"], [], [], uuids=True)
        fake = self._mock_cmd(dmesg_out="apple-dcp: firmware bug: harmless notice\nsome-drv: internal error: retried\n")
        with mock.patch.object(suite, "run_cmd", side_effect=fake):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        self.assertEqual(doc["result"], "pass")
        self.assertEqual(doc["cells"]["boot"]["hv_state"], "working")
        by = {c["name"]: c for c in doc["suites"]["boot"]["checks"]}
        self.assertEqual(by["boot.taint"]["level"], "pass")
        self.assertEqual(by["boot.oops"]["level"], "pass")
        self.assertEqual(by["boot.selinux"]["level"], "skip")

    def test_model_preserved_when_hostname_is_mini(self):
        _write(self.root, "/proc/device-tree/compatible", b"apple,j274\x00apple,t8103\x00apple,arm-platform\x00")
        _write(self.root, "/proc/device-tree/model", b"Apple Mac mini (M1, 2020)\x00")
        m = Machine()
        red = privacy.Redactor([], ["mini"], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", side_effect=self._mock_cmd()):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        self.assertEqual(doc["board"], "j274")
        self.assertEqual(doc["machine"]["model"], "Apple Mac mini (M1, 2020)")

    def test_boot_non_selinux_distro_skips_selinux(self):
        os.unlink(os.path.join(self.root, "sys/fs/selinux/enforce"))
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", side_effect=self._mock_cmd()):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        self.assertEqual(doc["result"], "pass")
        self.assertEqual(doc["exit"], 0)
        by = {c["name"]: c for c in doc["suites"]["boot"]["checks"]}
        self.assertEqual(by["boot.selinux"]["level"], "skip")

    def test_kernel_warning_is_reported_with_its_place(self):
        cut = "[   12.1] ------------[ cut here ]------------\n"
        for log, count, text in (
            (cut + "[   12.1] WARNING: drivers/a/b.c:42 at b_probe+0x1c/0x40 [b], CPU#3: kworker/3:1/77\n", 1, "b.c:42 at b_probe"),
            (cut + "[   12.1] WARNING: at b_probe+0x1c/0x40, CPU#3: kworker/3:1/77\n", 1, "at b_probe"),
            (cut + "[   12.1] WARNING: CPU: 3 PID: 77 at drivers/a/b.c:42 b_probe+0x1c/0x40\n", 1, "b.c:42 b_probe"),
            (cut + cut, 2, "cut here"),
            ("WARNING: this driver is experimental\n", 0, "0 kernel oops"),
        ):
            red = privacy.Redactor([], [], [], [], uuids=True)
            with self.subTest(log=log), \
                 mock.patch.object(suite, "run_cmd", side_effect=self._mock_cmd(dmesg_out=log)):
                doc = suite.run_suites(Machine(), names=["boot"], redactor=red)["suites"]["boot"]
            row = next(c for c in doc["checks"] if c["name"] == "boot.oops")
            self.assertEqual(row["level"], "warn" if count else "pass")
            self.assertEqual(doc["details"]["kernel_log"]["warn_count"], count)
            self.assertIn(text, row["reason"])

    def test_redaction_strips_serial_and_write_outputs_0600(self):
        m = Machine()
        red = privacy.Redactor(["alice"], ["secret-host"], ["C02TESTSERIAL99"], ["HomeWiFi"], uuids=True)
        fake = self._mock_cmd(dmesg_out="WARNING: CPU: 0 serial C02TESTSERIAL99 on secret-host 10.1.1.200\n")
        with mock.patch.object(suite, "run_cmd", side_effect=fake):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        raw = json.dumps(doc)
        self.assertNotIn("C02TESTSERIAL99", raw)
        self.assertNotIn("secret-host", raw)
        self.assertNotIn("10.1.1.200", raw)
        text = suite.render(doc)
        self.assertIn("Hardware-validation cells (j616s)", text)
        self.assertIn("boot", text)

        outdir = os.path.join(self.root, "out")
        jpath, tpath = suite.write(doc, outdir)
        self.assertTrue(os.path.basename(jpath).startswith("j616s-suite"))
        self.assertEqual(stat.S_IMODE(os.stat(jpath).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(tpath).st_mode), 0o600)

    def test_board_id_preserved_when_hostname_matches_board(self):
        _write(self.root, "/proc/device-tree/compatible", b"apple,k114s\x00apple,t6050\x00apple,arm-platform\x00")
        _write(self.root, "/proc/device-tree/model", b"Apple MacBook Pro (14-inch, M5 Pro)\x00")
        m = Machine()
        red = privacy.Redactor([], ["k114s"], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", side_effect=self._mock_cmd()):
            doc = suite.run_suites(m, names=["boot"], redactor=red)
        self.assertEqual(doc["host"], "<host>")
        self.assertEqual(doc["board"], "k114s")
        self.assertEqual(doc["machine"]["board"], "apple,k114s")
        self.assertIn("apple,k114s", doc["machine"]["compatible"])

    def test_cli_list_and_unknown_suite(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["suite", "--list", "--json", "--log", os.devnull])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["schema"], "aurora-diag/suite-list")
        self.assertTrue(any(s["name"] == "boot" for s in data["suites"]))

        with mock.patch("sys.stderr", io.StringIO()):
            rc = cli.main(["suite", "nonexistent-suite", "--log", os.devnull])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
