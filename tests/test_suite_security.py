# SPDX-License-Identifier: MIT
"""Fixture tests for `aurora-diag suite security`."""

import json
import os
import tempfile
import unittest
from unittest import mock

from aurora_diag import privacy, suite, sysfs
from aurora_diag.machine import Machine


def _write(root, rel, content):
    path = os.path.join(root, rel.lstrip("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb" if isinstance(content, bytes) else "w") as f:
        f.write(content)


class SuiteSecurityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self._old_root = sysfs.ROOT
        sysfs.ROOT = self.root
        _write(self.root, "/proc/device-tree/compatible", b"apple,j713\x00apple,t8132\x00apple,arm-platform\x00")
        _write(self.root, "/proc/device-tree/model", b"Apple MacBook Air (13-inch, M4)\x00")
        _write(self.root, "/sys/firmware/devicetree/base/chosen/aurora,os-fw-version", b"27.2\x00")
        _write(self.root, "/sys/firmware/devicetree/base/chosen/aurora,system-fw-version", b"27.2\x00")
        _write(self.root, "/sys/firmware/devicetree/base/chosen/aurora,aura-stage2-version", b"v1.0.0b21.1\x00")
        _write(self.root, "/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c", b"\x06\x00\x00\x00\x00")
        _write(self.root, "/sys/kernel/security/lockdown", "[none] integrity confidentiality\n")
        _write(
            self.root,
            "/proc/crypto",
            "name         : ctr(aes)\ndriver       : ctr-aes-apple-sio\n\n"
            "name         : gcm(aes)\ndriver       : gcm-aes-ce\n\n",
        )

    def tearDown(self):
        sysfs.ROOT = self._old_root
        self._tmp.cleanup()

    def test_stub272_and_apple_aes_pass_unlocked_boot(self):
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", return_value=(None, "", "", "command not found: fwupdmgr")):
            doc = suite.run_suites(m, names=["security"], redactor=red)
        self.assertEqual(doc["result"], "pass")
        self.assertEqual(doc["cells"]["stub-272"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["crypto-aes"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["secure-boot"]["hv_state"], "untested")
        self.assertEqual(doc["cells"]["boot-attestation"]["hv_state"], "untested")

    def test_secure_boot_tpm_and_fwupd_all_pass(self):
        _write(self.root, "/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c", b"\x06\x00\x00\x00\x01")
        _write(self.root, "/sys/kernel/security/lockdown", "none [integrity] confidentiality\n")
        os.makedirs(os.path.join(self.root, "sys/class/tpm/tpm0"))
        _write(self.root, "/sys/kernel/security/tpm0/binary_bios_measurements", b"\x00" * 128)
        fwupd_json = json.dumps({
            "HostSecurityId": "HSI:2!",
            "HostSecurityAttributes": [{"HsiResult": "enabled"}, {"HsiResult": "enabled"}],
        })
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", return_value=(0, fwupd_json, "", None)):
            doc = suite.run_suites(m, names=["security"], redactor=red)
        self.assertEqual(doc["result"], "pass")
        self.assertEqual(doc["cells"]["secure-boot"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["device-security"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["boot-attestation"]["status"], "pass")

    def test_pre272_stub_warns(self):
        _write(self.root, "/sys/firmware/devicetree/base/chosen/aurora,os-fw-version", b"13.5\x00")
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", return_value=(None, "", "", "command not found: fwupdmgr")):
            doc = suite.run_suites(m, names=["security"], redactor=red)
        self.assertEqual(doc["cells"]["stub-272"]["status"], "warn")

    def test_unconfirmed_firmware_is_not_a_confirmed_old_release(self):
        chosen = "/sys/firmware/devicetree/base/chosen/"
        for os_fw, sys_fw, status, state, message in (
            ("27.2", "unknown", "warn", "partial", "unconfirmed system firmware"),
            ("27.2", None, "warn", "partial", "unconfirmed system firmware"),
            ("27.2", "27.3x", "warn", "partial", "unconfirmed system firmware"),
            ("unknown", "27.3", "warn", "partial", "unconfirmed OS firmware"),
            ("unknown", "unknown", "warn", "untested", "unconfirmed OS and system firmware"),
            ("26.6.2", "unknown", "warn", "partial", "pre-27.2"),
            ("27.2", "27.3", "pass", "working", "27.2+ stub"),
            (None, None, "skip", "untested", "no os-fw"),
        ):
            with self.subTest(os_fw=os_fw, sys_fw=sys_fw):
                for name, value in (("os", os_fw), ("system", sys_fw)):
                    rel = chosen + "aurora," + name + "-fw-version"
                    if value is None:
                        path = os.path.join(self.root, rel.lstrip("/"))
                        if os.path.exists(path):
                            os.remove(path)
                    else:
                        _write(self.root, rel, value.encode() + b"\x00")
                red = privacy.Redactor([], [], [], [], uuids=True)
                with mock.patch.object(suite, "run_cmd", return_value=(None, "", "", "unavailable")):
                    doc = suite.run_suites(Machine(), names=["security"], redactor=red)
                cell = doc["cells"]["stub-272"]
                self.assertEqual((cell["status"], cell["hv_state"]), (status, state))
                security = doc["suites"]["security"]
                row = next(c for c in security["checks"] if c["name"] == "security.stub_fw")
                self.assertIn(message, row["reason"])

    def test_system_build_hint_never_qualifies_an_unknown_release(self):
        chosen = "/sys/firmware/devicetree/base/chosen/"
        _write(self.root, chosen + "aurora,system-fw-version", b"unknown\x00")
        for build, matches in (("mBoot-20457.61.4", True), ("mBoot-20457.61.4.1", False)):
            with self.subTest(build=build):
                _write(self.root, chosen + "aurora,iboot1-version", build.encode() + b"\x00")
                red = privacy.Redactor([], [], [], [], uuids=True)
                with mock.patch.object(suite, "run_cmd", return_value=(None, "", "", "unavailable")):
                    doc = suite.run_suites(Machine(), names=["security"], redactor=red)
                cell = doc["cells"]["stub-272"]
                self.assertEqual(cell["status"], "warn")
                self.assertEqual(cell["hv_state"], "partial")
                self.assertEqual("27.3 (26C60)" in cell["summary"], matches)
                self.assertEqual(doc["suites"]["security"]["details"]["firmware"]["iboot1"], build)

    def test_fwupd_error_json_skips_instead_of_false_pass(self):
        err_json = json.dumps({"Error": {"Domain": "FwupdError", "Code": 10, "Message": "Host Security ID (HSI) is not supported"}})
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", return_value=(1, err_json, "", None)):
            doc = suite.run_suites(m, names=["security"], redactor=red)
        self.assertEqual(doc["cells"]["device-security"]["status"], "skip")
        self.assertEqual(doc["cells"]["device-security"]["hv_state"], "untested")


if __name__ == "__main__":
    unittest.main()
