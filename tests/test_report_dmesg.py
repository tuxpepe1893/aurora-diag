# SPDX-License-Identifier: MIT
"""The kernel log section of `aurora-diag report`."""

import subprocess
import unittest
from unittest import mock

from aurora_diag import report

DRIVER = ["apple-dcp 1.dcp: crashed", "macsmc-power: IN=5 V is low"]
PACKETS = [
    "[UFW BLOCK] IN=wlan0 OUT= MAC=00:00:5e:00:53:01:00:00:5e:00:53:02:08:00 SRC=192.0.2.1 DST=192.0.2.2 LEN=60 PROTO=UDP",
    "DROP:IN= OUT=eth0 SRC=2001:db8::1 DST=2001:db8::2 LEN=60 PROTO=TCP",
]


class KernelLog(unittest.TestCase):
    def dmesg(self, lines):
        done = subprocess.CompletedProcess([], 0, "".join(line + "\n" for line in lines), "")
        with mock.patch("shutil.which", return_value="/usr/bin/dmesg"), \
             mock.patch("subprocess.run", return_value=done):
            return report._dmesg()

    def test_firewall_packets_do_not_push_out_driver_messages(self):
        got = self.dmesg(DRIVER + PACKETS * 40)
        self.assertEqual(got["last"], DRIVER)
        self.assertEqual((got["count"], got["firewall_lines"]), (2, 80))

    def test_without_packets_the_last_40_lines_stay(self):
        lines = ["drv: error %d" % i for i in range(50)]
        got = self.dmesg(lines)
        self.assertEqual(got["last"], lines[-40:])
        self.assertEqual((got["count"], got["firewall_lines"]), (50, 0))


if __name__ == "__main__":
    unittest.main()
