# SPDX-License-Identifier: MIT
"""Fixture tests for `aurora-diag suite storage`."""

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


class SuiteStorageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self._old_root = sysfs.ROOT
        sysfs.ROOT = self.root
        _write(self.root, "/proc/device-tree/compatible", b"apple,j616s\x00apple,t6040\x00apple,arm-platform\x00")
        _write(self.root, "/proc/device-tree/model", b"Apple MacBook Pro (16-inch, M4 Pro)\x00")
        _write(self.root, "/sys/class/nvme/nvme0/model", "APPLE SSD AP1024Z\n")
        _write(self.root, "/sys/class/nvme/nvme0/firmware_rev", "3870.100\n")
        _write(self.root, "/sys/class/nvme/nvme0/state", "live\n")
        _write(self.root, "/sys/class/nvme/nvme0/transport", "apple-ans\n")
        _write(self.root, "/sys/class/nvme/nvme0/queue_count", "2\n")
        _write(self.root, "/sys/class/nvme/nvme0/nvme0n1/nsid", "1\n")
        _write(self.root, "/sys/block/nvme0n1/size", "2000000000\n")
        _write(self.root, "/sys/class/nvme/nvme0/hwmon0/temp1_input", "38000\n")

    def tearDown(self):
        sysfs.ROOT = self._old_root
        self._tmp.cleanup()

    def test_nvme_live_and_smart_passed_strips_serial(self):
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        smart_doc = {
            "serial_number": "NVME-SECRET-SERIAL-1234",
            "smart_status": {"passed": True},
            "nvme_smart_health_information_log": {
                "critical_warning": 0,
                "temperature": 38,
                "available_spare": 100,
                "available_spare_threshold": 99,
                "percentage_used": 2,
                "media_errors": 0,
                "unsafe_shutdowns": 1,
            },
        }
        # The suite also warns when "/" is nearly full. Here that would be the disk of the test machine.
        disk = mock.Mock(f_frsize=4096, f_blocks=100_000_000, f_bavail=50_000_000)
        with mock.patch("os.geteuid", return_value=0), \
             mock.patch("os.statvfs", return_value=disk), \
             mock.patch.object(suite, "run_cmd", return_value=(0, json.dumps(smart_doc), "", None)):
            doc = suite.run_suites(m, names=["storage"], redactor=red)
        self.assertEqual(doc["result"], "pass")
        self.assertEqual(doc["cells"]["nvme"]["hv_state"], "working")
        self.assertNotIn("NVME-SECRET-SERIAL-1234", json.dumps(doc))

    def test_nvme_critical_warning_fails(self):
        m = Machine()
        red = privacy.Redactor([], [], [], [], uuids=True)
        smart_doc = {
            "smart_status": {"passed": False},
            "nvme_smart_health_information_log": {"critical_warning": 1, "media_errors": 3},
        }
        with mock.patch("os.geteuid", return_value=0), \
             mock.patch.object(suite, "run_cmd", return_value=(0, json.dumps(smart_doc), "", None)):
            doc = suite.run_suites(m, names=["storage"], redactor=red)
        self.assertEqual(doc["result"], "fail")
        self.assertEqual(doc["cells"]["nvme"]["hv_state"], "broken")


if __name__ == "__main__":
    unittest.main()
