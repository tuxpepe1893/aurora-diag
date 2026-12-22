# SPDX-License-Identifier: MIT
"""Fixture tests for `aurora-diag suite security`."""

import json
import os
import tempfile
import unittest
from unittest import mock

from aurora_diag import privacy, suite, sysfs
from aurora_diag.machine import Machine

BOOT = "/sys/firmware/aurora/boot_security/"
FLAVOUR = "/sys/firmware/devicetree/base/chosen/aurora,boot-security/flavour"
EFI = "/sys/firmware/efi/efivars/%s-8be4df61-93ca-11d2-aa0d-00e098032b8c"
EFI_ATTRS = b"\x06\x00\x00\x00"
MEASUREMENTS = "".join(record + " " + "ab" * 32 + "\n" for record in (
    "u-boot enforce efi-image verified",
    "stage2 enforce kernel verified",
    "stage2 enforce dtb verified",
    "stage2 enforce payloads verified",
    "stage1 enforce next-stage verified",
))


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
        _write(self.root, EFI % "SecureBoot", EFI_ATTRS + b"\x00")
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

    def _probe(self, response, rc=0, daemon=None):
        def fake_run(cmd, **kwargs):
            if cmd[0] == "busctl":
                self.assertIn("--auto-start=no", cmd)
                self.assertEqual(cmd[-1], "HostSecurityId")
                if daemon is None:
                    return None, "", "", "command not found: busctl"
                return 0, json.dumps(daemon), "", None
            self.assertEqual(cmd, ["fwupdmgr", "security", "--json", "--no-authenticate"])
            return rc, json.dumps(response), "", None

        with mock.patch.object(suite, "run_cmd", side_effect=fake_run):
            return suite.run_suites(Machine(), names=["security"], redactor=privacy.Redactor([], [], [], []))

    def test_fwupd_current_attributes_use_flags_and_ignore_events(self):
        result = self._probe({
            "SecurityAttributes": [
                {"AppstreamId": "org.fwupd.hsi.Uefi.Db", "HsiResult": "not-found",
                 "HsiResultSuccess": "valid", "Flags": ["success"], "Guid": "device-private"},
                {"AppstreamId": "org.fwupd.hsi.Tpm.Version20", "HsiResult": "not-found"},
                {"AppstreamId": "org.fwupd.hsi.Mtd.Locked", "HsiResult": "not-supported",
                 "Flags": ["missing-data"]},
                {"AppstreamId": "org.fwupd.hsi.Apple.BootChain", "HsiResult": "not-enabled",
                 "Flags": ["runtime-issue"]},
                {"HsiResult": "enabled", "Flags": ["unsuccessful"]},
            ],
            "SecurityEvents": [{"HsiResult": "enabled", "Flags": ["success"], "Name": "event-private"}],
        }, daemon={"type": "s", "data": "HSI:INVALID:arch[aarch64] (v2.1.10)"})
        ds = result["suites"]["security"]["details"]["device_security"]
        self.assertEqual((ds["attr_count"], ds["passed_count"], ds["missing_count"]), (5, 1, 1))
        self.assertTrue(ds["attributes"][0]["success"])
        self.assertFalse(ds["attributes"][1]["success"])
        self.assertEqual(ds["hsi"], "HSI:INVALID:arch[aarch64] (v2.1.10)")
        self.assertNotIn("-private", json.dumps(ds))
        cell = result["cells"]["device-security"]
        self.assertEqual((cell["status"], cell["hv_state"]), ("warn", "partial"))
        self.assertIn("no overall HSI rating", cell["summary"])

    def test_missing_fwupd_result_preserves_other_failures(self):
        doc = self._probe({"SecurityAttributes": [
            {"HsiResult": "enabled", "Flags": ["success"]},
            {"HsiResult": "not-enabled"},
            {"AppstreamId": "org.fwupd.hsi.Iommu", "Flags": ["missing-data", "success"]},
        ]})
        ds = doc["suites"]["security"]["details"]["device_security"]
        self.assertEqual((ds["attr_count"], ds["passed_count"], ds["missing_count"]), (3, 1, 1))
        self.assertEqual(ds["attributes"][2]["result"], "unknown")
        self.assertFalse(ds["attributes"][2]["success"])
        cell = doc["cells"]["device-security"]
        self.assertEqual(cell["status"], "warn")
        self.assertIn("1 unsuccessful", cell["summary"])

    def test_qspi_driver_guard_cannot_satisfy_missing_hardware_lock_data(self):
        attrs = [{"AppstreamId": "org.fwupd.hsi.Mtd.Locked", "HsiResult": "not-supported",
                  "Flags": ["missing-data"]}]
        for guard, state in (("Y", True), ("N", False), ("unknown", None)):
            with self.subTest(guard=guard):
                _write(self.root, "/sys/module/spi_apple_qspi/parameters/read_only", guard)
                doc = self._probe({"SecurityAttributes": attrs})
                ds = doc["suites"]["security"]["details"]["device_security"]
                self.assertIs(ds.get("qspi_read_only"), state)
                self.assertEqual((ds["passed_count"], ds["missing_count"]), (0, 1))
                self.assertEqual(doc["cells"]["device-security"]["status"], "warn")

    def test_fwupd_legacy_attrs_work_without_daemon(self):
        doc = self._probe({"HostSecurityAttrs": [{"HsiResult": "locked", "Flags": ["success"]}]})
        ds = doc["suites"]["security"]["details"]["device_security"]
        self.assertEqual(ds["passed_count"], 1)
        self.assertIsNone(ds["hsi"])

    def test_invalid_or_failed_fwupd_responses_never_pass(self):
        for attrs, rc in (([], 0), ({}, 0), ([None], 0), ([{}], 0),
                          ([{"HsiResult": "enabled", "Flags": "success"}], 0),
                          ([{"HsiResult": "enabled", "Flags": ["success"]}], 1)):
            with self.subTest(attrs=attrs, rc=rc):
                doc = self._probe({"HostSecurityId": "HSI:2", "SecurityAttributes": attrs}, rc=rc)
                self.assertEqual(doc["cells"]["device-security"]["status"], "skip")

    def test_stub272_and_apple_aes_pass_unlocked_boot(self):
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", return_value=(None, "", "", "command not found: fwupdmgr")):
            doc = suite.run_suites(m, names=["security"], redactor=red)
        self.assertEqual(doc["result"], "warn")
        self.assertEqual(doc["cells"]["stub-272"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["crypto-aes"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["secure-boot"]["hv_state"], "untested")
        self.assertEqual(doc["cells"]["secure-boot"]["status"], "warn")
        self.assertEqual(doc["cells"]["boot-attestation"]["hv_state"], "untested")

    def _efi_boot(self):
        _write(self.root, EFI % "SecureBoot", EFI_ATTRS + b"\x01")
        _write(self.root, EFI % "SetupMode", EFI_ATTRS + b"\x00")
        _write(self.root, "/sys/kernel/security/lockdown", "none [integrity] confidentiality\n")

    def _enforced_boot(self):
        self._efi_boot()
        _write(self.root, BOOT + "state", "verified\n")
        _write(self.root, BOOT + "advisory", "0\n")
        _write(self.root, BOOT + "stage1_flavour", "secure\n")
        _write(self.root, FLAVOUR, b"secure\x00")
        _write(self.root, BOOT + "uefi_secure_boot", "enforcing\n")
        _write(self.root, BOOT + "policy", "u-boot enforce, stage2 enforce, stage1 enforce\n")
        _write(self.root, BOOT + "measurements", MEASUREMENTS)

    def test_secure_boot_tpm_and_fwupd_passive_evidence(self):
        self._enforced_boot()
        os.makedirs(os.path.join(self.root, "sys/class/tpm/tpm0"))
        _write(self.root, "/sys/kernel/security/tpm0/binary_bios_measurements", b"\x00" * 128)
        fwupd_json = json.dumps({
            "HostSecurityId": "HSI:2",
            "HostSecurityAttributes": [{"HsiResult": "enabled", "Flags": ["success"]}],
        })
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        with mock.patch.object(suite, "run_cmd", return_value=(0, fwupd_json, "", None)):
            doc = suite.run_suites(m, names=["security"], redactor=red)
        self.assertEqual(doc["result"], "pass")
        self.assertEqual(doc["cells"]["secure-boot"]["status"], "pass")
        self.assertEqual(doc["cells"]["secure-boot"]["hv_state"], "partial")
        self.assertNotIn("ab" * 32, json.dumps(doc))
        self.assertEqual(doc["cells"]["device-security"]["hv_state"], "working")
        self.assertEqual(doc["cells"]["boot-attestation"]["status"], "pass")

    def test_efi_and_lockdown_do_not_establish_the_aurora_chain(self):
        self._efi_boot()
        doc = self._probe({})
        self.assertEqual(doc["cells"]["secure-boot"]["status"], "warn")
        self.assertIn("chain unavailable", doc["cells"]["secure-boot"]["summary"])
        self._enforced_boot()
        _write(self.root, BOOT + "state", "partial\n")
        _write(self.root, BOOT + "policy", "u-boot enforce, stage2 off, stage1 enforce\n")
        _write(self.root, FLAVOUR, b"dev\x00")
        measured = MEASUREMENTS.replace("stage2 enforce", "stage2 off").replace(
            "kernel verified", "kernel measured").replace("dtb verified", "dtb measured")
        _write(self.root, BOOT + "measurements", "".join(
            line for line in measured.splitlines(keepends=True) if "payloads" not in line))
        _write(self.root, "/dev/sep-attest", b"")
        doc = self._probe({})
        cell = doc["cells"]["secure-boot"]
        self.assertEqual((cell["status"], cell["hv_state"]), ("warn", "partial"))
        self.assertIn("stage2 off", cell["summary"])
        chain = doc["suites"]["security"]["details"]["secure_boot"]["chain"]
        self.assertEqual(chain["stage2_flavour"], "dev")
        self.assertFalse(chain["measurements_verified"])
        self.assertFalse(chain["reports_enforcement"])
        self.assertIn("quote untested", doc["cells"]["boot-attestation"]["summary"])
        self.assertEqual(doc["cells"]["boot-attestation"]["hv_state"], "untested")

    def test_inconsistent_boot_evidence_cannot_pass(self):
        for path, value in (
            (EFI % "SetupMode", EFI_ATTRS + b"\x01"),
            (EFI % "SetupMode", EFI_ATTRS),
            (EFI % "SecureBoot", EFI_ATTRS + b"\x01\x00"),
            ("/sys/kernel/security/lockdown", "[none] integrity confidentiality"),
            ("/sys/kernel/security/lockdown", "[none] [integrity] confidentiality"),
            (BOOT + "state", "partial"),
            (BOOT + "advisory", "1"),
            (BOOT + "stage1_flavour", "dev"),
            (FLAVOUR, b"dev\x00"),
            (BOOT + "uefi_secure_boot", "audit"),
            (BOOT + "policy", "stage1 enforce, stage2 audit, u-boot enforce"),
            (BOOT + "policy", "stage1 enforce, stage2 off, stage2 enforce, u-boot enforce"),
            (BOOT + "measurements", MEASUREMENTS.replace("kernel verified", "kernel measured")),
            (BOOT + "measurements", MEASUREMENTS.replace("stage2 enforce", "stage2 audit")),
            (BOOT + "measurements", MEASUREMENTS.replace("ab" * 32, "0" * 64, 1)),
            (BOOT + "measurements", MEASUREMENTS.rstrip()[:-1]),
            (BOOT + "measurements", MEASUREMENTS * 2),
            (BOOT + "measurements", MEASUREMENTS + "malformed\n"),
        ):
            with self.subTest(path=path, value=value):
                self._enforced_boot()
                _write(self.root, path, value)
                self.assertEqual(self._probe({})["cells"]["secure-boot"]["status"], "warn")

    def test_every_handoff_required_and_additional_efi_images_checked(self):
        self._enforced_boot()
        for missing in MEASUREMENTS.splitlines(keepends=True):
            with self.subTest(component=missing.split()[2]):
                _write(self.root, BOOT + "measurements", MEASUREMENTS.replace(missing, ""))
                self.assertEqual(self._probe({})["cells"]["secure-boot"]["status"], "warn")
        extra = MEASUREMENTS.splitlines(keepends=True)[0]
        for verdict, status in (("verified", "pass"), ("measured", "warn")):
            _write(self.root, BOOT + "measurements", MEASUREMENTS + extra.replace("verified", verdict))
            self.assertEqual(self._probe({})["cells"]["secure-boot"]["status"], status)

    def test_efi_variables_must_have_global_guid(self):
        self._enforced_boot()
        os.remove(sysfs.root(EFI % "SecureBoot"))
        _write(self.root, "/sys/firmware/efi/efivars/SecureBoot-other", EFI_ATTRS + b"\x01")
        doc = self._probe({})
        self.assertIsNone(doc["suites"]["security"]["details"]["secure_boot"]["secure_boot"])
        self.assertEqual(doc["cells"]["secure-boot"]["status"], "warn")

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
            ("27.3 beta", "27.3 RC", "pass", "working", "27.2+ stub"),
            ("27.3 betaX", "27.3", "warn", "partial", "unconfirmed OS firmware"),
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
