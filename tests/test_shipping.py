# SPDX-License-Identifier: MIT
import copy
import json
import os
import unittest
from unittest import mock

from aurora_diag import gates, glload, platform_gate as platform, session_gate, sysfs
from aurora_diag.machine import Machine
from test_gates import GateTestBase, _w


class PlatformTests(GateTestBase):
    def setUp(self):
        super().setUp()
        self.kms = {}
        for card, name, driver, crtc, hz in ((1, "DP-1", "apple-drm", 47, 120),
                                              (1, "DP-2", "apple-drm", 60, 119.88),
                                              (2, "HDMI-A-2", "nvidia", 47, 239.99)):
            full = "card%d-%s" % (card, name)
            for attr, val in (("status", "connected"), ("enabled", "enabled"), ("dpms", "On")):
                _w(self.root, "/sys/class/drm/%s/%s" % (full, attr), val)
            link = sysfs.root("/sys/class/drm/card%d/device/driver" % card)
            os.makedirs(os.path.dirname(link), exist_ok=True)
            if not os.path.lexists(link):
                os.symlink(driver, link)
            mode = {"w": 3840, "h": 2160, "refresh_Hz": hz}
            self.kms[full] = {"crtc": {"id": crtc, "mode": mode}}
        for n, name in enumerate(("Apple MTP keyboard Keyboard", "Apple MTP multi-touch")):
            _w(self.root, "/sys/class/input/event%d/device/name" % n, name)
        for node, drv in (("a.pmp", "apple_pmp"), ("a:performance-controller@3", "apple-clpc")):
            link = sysfs.root("/sys/bus/platform/devices/%s/driver" % node)
            os.makedirs(os.path.dirname(link))
            os.symlink(drv, link)
        _w(self.root, "/sys/class/hwmon/hwmon0/temp1_input", "45500")
        _w(self.root, "/proc/sys/kernel/random/boot_id", "secret-bootid")
        for key, value in (("idVendor", "abcd"), ("idProduct", "1234"), ("serial", "private"),
                           ("devnum", "4"), ("authorized", "1")):
            _w(self.root, "/sys/bus/usb/devices/1-2/" + key, value)
        self.specs = ["dcp:DP:3840x2160@120"] * 2 + ["nvidia:HDMI:3840x2160@240"]

    def gate(self, before=None, kernel=None):
        radios = dict(hci=True, powered=True, wifi=True, linked=True)
        with mock.patch.object(gates, "_kms_connectors", return_value=self.kms), \
                mock.patch.object(platform, "_radios", return_value=radios), \
                mock.patch.object(platform, "_kernel", return_value=kernel or {"first_dcp_s": 1}):
            return platform.gate_platform(Machine(), self.specs, require_clpc=True, before=before,
                                          redactor=self._redactor())

    def test_independent_pipes_and_privacy(self):
        d = self.gate()
        self.assertEqual(d["exit"], 0, d["checks"])
        self.assertNotIn("secret-bootid", json.dumps(d))
        self.assertNotIn("private", json.dumps(d))
        self.assertEqual(d["details"]["power"]["peak_C"], 45.5)

    def test_egpu_cannot_replace_dcp_or_clone(self):
        self.kms["card1-DP-2"]["crtc"]["id"] = 47
        self.assertEqual(self.gate()["exit"], 2)
        _w(self.root, "/sys/class/drm/card1-DP-2/status", "disconnected")
        self.assertEqual(self.gate()["exit"], 2)

    def test_preferred_mode_or_disabled_screen_cannot_pass(self):
        _w(self.root, "/sys/class/drm/card1-DP-1/modes", "3840x2160")
        self.kms["card1-DP-1"]["crtc"]["mode"]["refresh_Hz"] = 60
        self.assertEqual(self.gate()["exit"], 2)
        self.kms["card1-DP-1"]["crtc"]["mode"]["refresh_Hz"] = 120
        _w(self.root, "/sys/class/drm/card1-DP-1/dpms", "Off")
        self.assertEqual(self.gate()["exit"], 2)

    def test_external_keyboard_cannot_substitute(self):
        _w(self.root, "/sys/class/input/event0/device/name", "USB Keyboard")
        self.assertEqual(self.gate()["exit"], 2)

    def test_m1_m2_macbook_spi_hid_and_no_pmp_passes(self):
        _w(self.root, "/proc/device-tree/compatible", b"apple,j316s\0apple,t6000\0apple,arm-platform\0")
        _w(self.root, "/proc/device-tree/model", b"Apple MacBook Pro (16-inch, M1 Pro, 2021)\0")
        _w(self.root, "/proc/device-tree/soc/spi@23510c000/input@0/compatible", b"apple,spi-hid-transport\0")
        _w(self.root, "/proc/device-tree/soc/pmp@0/compatible", b"apple,t6000-pmp-v2\0")
        _w(self.root, "/proc/device-tree/soc/pmp@0/status", b"disabled\0")
        os.unlink(sysfs.root("/sys/bus/platform/devices/a.pmp/driver"))
        os.rmdir(sysfs.root("/sys/bus/platform/devices/a.pmp"))
        _w(self.root, "/sys/class/input/event0/device/name", "Apple SPI Keyboard")
        _w(self.root, "/sys/class/input/event1/device/name", "Apple SPI Trackpad")

        radios = dict(hci=True, powered=True, wifi=True, linked=True)
        with mock.patch.object(gates, "_kms_connectors", return_value=self.kms), \
                mock.patch.object(platform, "_radios", return_value=radios), \
                mock.patch.object(platform, "_kernel", return_value={"first_dcp_s": 1}):
            d = platform.gate_platform(Machine(), self.specs, redactor=self._redactor())
        self.assertEqual(d["exit"], 0, d["checks"])
        self.assertEqual(d["details"]["input"], {"transport": "spi", "keyboard": True, "trackpad": True})
        by_name = {c["name"]: c for c in d["checks"]}
        self.assertEqual(by_name["spi.keyboard"]["level"], "pass")
        self.assertEqual(by_name["spi.trackpad"]["level"], "pass")
        self.assertEqual(by_name["pmp"]["level"], "pass")
        self.assertIn("not applicable", by_name["pmp"]["reason"])

        # Missing SPI trackpad must fail on SPI-HID MacBook.
        _w(self.root, "/sys/class/input/event1/device/name", "USB Mouse")
        with mock.patch.object(gates, "_kms_connectors", return_value=self.kms), \
                mock.patch.object(platform, "_radios", return_value=radios), \
                mock.patch.object(platform, "_kernel", return_value={"first_dcp_s": 1}):
            bad = platform.gate_platform(Machine(), self.specs, redactor=self._redactor())
        self.assertEqual(bad["exit"], 2)
        self.assertEqual({c["name"]: c["level"] for c in bad["checks"]}["spi.trackpad"], "fail")

    def test_desktop_without_builtin_input_or_pmp_passes(self):
        _w(self.root, "/proc/device-tree/compatible", b"apple,j473\0apple,t8112\0apple,arm-platform\0")
        _w(self.root, "/proc/device-tree/model", b"Apple Mac mini (M2, 2023)\0")
        os.unlink(sysfs.root("/sys/bus/platform/devices/a.pmp/driver"))
        os.rmdir(sysfs.root("/sys/bus/platform/devices/a.pmp"))
        _w(self.root, "/sys/class/input/event0/device/name", "USB Keyboard")
        _w(self.root, "/sys/class/input/event1/device/name", "USB Mouse")
        radios = dict(hci=True, powered=True, wifi=True, linked=True)
        with mock.patch.object(gates, "_kms_connectors", return_value=self.kms), \
                mock.patch.object(platform, "_radios", return_value=radios), \
                mock.patch.object(platform, "_kernel", return_value={"first_dcp_s": 1}):
            d = platform.gate_platform(Machine(), self.specs, redactor=self._redactor())
        self.assertEqual(d["exit"], 0, d["checks"])
        names = {c["name"] for c in d["checks"]}
        self.assertFalse(any(n.startswith(("mtp.", "spi.")) for n in names))

    def test_mtp_and_pmp_enforced_when_present_in_dt(self):
        _w(self.root, "/proc/device-tree/soc/mtp@0/compatible", b"apple,t6041-mtp\0apple,mtp\0")
        _w(self.root, "/proc/device-tree/soc/pmp@0/compatible", b"apple,t6041-pmp-v2\0apple,t6000-pmp-v2\0")
        self.assertEqual(self.gate()["exit"], 0)

        # Unbound PMP must fail when PMP is in DT.
        os.unlink(sysfs.root("/sys/bus/platform/devices/a.pmp/driver"))
        os.rmdir(sysfs.root("/sys/bus/platform/devices/a.pmp"))
        d = self.gate()
        self.assertEqual(d["exit"], 2)
        self.assertEqual({c["name"]: c["level"] for c in d["checks"]}["pmp"], "fail")

        # Restore PMP, but substitute SPI keyboard on MTP MacBook: must fail.
        link = sysfs.root("/sys/bus/platform/devices/a.pmp/driver")
        os.makedirs(os.path.dirname(link))
        os.symlink("apple_pmp", link)
        _w(self.root, "/sys/class/input/event0/device/name", "Apple SPI Keyboard")
        d = self.gate()
        self.assertEqual(d["exit"], 2)
        self.assertEqual({c["name"]: c["level"] for c in d["checks"]}["mtp.keyboard"], "fail")

    def test_fans_present_and_fanless(self):
        # Fanless Mac (no fan*_input): clean not-applicable pass.
        d = self.gate()
        self.assertEqual(d["exit"], 0, d["checks"])
        self.assertFalse(d["details"]["fans"]["present"])
        by_name = {c["name"]: c for c in d["checks"]}
        self.assertEqual(by_name["fans"]["level"], "pass")
        self.assertIn("fanless", by_name["fans"]["reason"])

        # Fan-equipped Mac: sane fan passes.
        _w(self.root, "/sys/class/hwmon/hwmon1/name", "macsmc_hwmon")
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_label", "Left Fan")
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_input", "2100")
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_min", "1200")
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_max", "5800")
        d = self.gate()
        self.assertEqual(d["exit"], 0, d["checks"])
        self.assertTrue(d["details"]["fans"]["present"])
        self.assertEqual(d["details"]["fans"]["count"], 1)
        self.assertEqual({c["name"]: c["level"] for c in d["checks"]}["fans"], "pass")

        # Inverted min > max fails.
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_min", "6000")
        d = self.gate()
        self.assertEqual(d["exit"], 2)
        self.assertEqual({c["name"]: c["level"] for c in d["checks"]}["fans"], "fail")

        # Negative RPM fails.
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_min", "1200")
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_input", "-10")
        d = self.gate()
        self.assertEqual(d["exit"], 2)
        self.assertEqual({c["name"]: c["level"] for c in d["checks"]}["fans"], "fail")

        # Unreadable RPM fails.
        _w(self.root, "/sys/class/hwmon/hwmon1/fan1_input", "invalid")
        d = self.gate()
        self.assertEqual(d["exit"], 2)
        self.assertEqual({c["name"]: c["level"] for c in d["checks"]}["fans"], "fail")

    def test_thermal_bounds_ignores_inactive_power_gated_sensors(self):
        # Simulate J615 M3 Air idle power-gated GPU die sensors reporting
        # negative or zero readings alongside valid positive sensors.
        _w(self.root, "/sys/class/hwmon/hwmon0/temp1_label", "SoC die")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp1_input", "40750")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp2_label", "Battery")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp2_input", "35000")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp3_label", "SoC die Tg0D")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp3_input", "-2849")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp4_label", "SoC die Tg0P")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp4_input", "-2849")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp5_label", "Idle Zero")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp5_input", "0")

        d = self.gate()
        self.assertEqual(d["exit"], 0, d["checks"])
        p = d["details"]["power"]
        self.assertEqual(p["sensors"], 2)
        self.assertEqual(p["ignored_inactive"], 3)
        self.assertEqual(p["min_C"], 35.0)
        self.assertEqual(p["peak_C"], 40.75)
        self.assertEqual(p["out_of_range"], [])
        by_name = {c["name"]: c for c in d["checks"]}
        self.assertEqual(by_name["thermal.readings"]["level"], "pass")
        self.assertIn("2 hwmon channels", by_name["thermal.readings"]["reason"])
        self.assertEqual(by_name["thermal.bounds"]["level"], "pass")

    def test_thermal_sanity_bounds(self):
        d = self.gate()
        self.assertEqual(d["exit"], 0, d["checks"])
        self.assertEqual({c["name"]: c["level"] for c in d["checks"]}["thermal.bounds"], "pass")

        for label, raw in (("SoC Die", "115000"), ("Bogus High", "200000"), ("Threshold", "110000")):
            _w(self.root, "/sys/class/hwmon/hwmon0/temp2_label", label)
            _w(self.root, "/sys/class/hwmon/hwmon0/temp2_input", raw)
            with self.subTest(raw=raw):
                bad = self.gate()
                self.assertEqual(bad["exit"], 2)
                self.assertEqual({c["name"]: c["level"] for c in bad["checks"]}["thermal.bounds"], "fail")
                self.assertEqual(len(bad["details"]["power"]["out_of_range"]), 1)
                self.assertEqual(bad["details"]["power"]["out_of_range"][0]["sensor"], label)

        # All-inactive (<= 0 only, zero valid positive channels) must fail.
        _w(self.root, "/sys/class/hwmon/hwmon0/temp1_input", "-2849")
        _w(self.root, "/sys/class/hwmon/hwmon0/temp2_input", "0")
        bad = self.gate()
        self.assertEqual(bad["exit"], 2)
        self.assertEqual(bad["details"]["power"]["sensors"], 0)
        self.assertEqual(bad["details"]["power"]["ignored_inactive"], 2)
        self.assertEqual(bad["details"]["power"]["out_of_range"], [])
        by_name = {c["name"]: c["level"] for c in bad["checks"]}
        self.assertEqual(by_name["thermal.readings"], "fail")
        self.assertEqual(by_name["thermal.bounds"], "fail")

    def test_kernel_journal_fallback(self):
        log = "[    1.020] mac kernel: apple-drm display-subsystem: bound 0.dcp"
        ring = "[  31.23] PM: suspend entry (deep)\n[  33.4] PM: suspend exit"
        with mock.patch.object(gates, "_run_cmd", side_effect=[(0, ring, "", None), (0, log, "", None)]), \
                mock.patch("shutil.which", return_value="journalctl"):
            self.assertEqual(platform._kernel(), dict(first_dcp_s=1.02, entry_s=31.23, exit_s=33.4, mode="deep"))

    def baseline(self):
        doc = self.gate()
        doc["details"]["sleep"].update(success=1, fail=0, suspended_s=4, monotonic_s=10)
        path = os.path.join(self.tmp.name, "before.json")
        with open(path, "w") as stream:
            json.dump(doc, stream)
        now = doc["details"]
        now["sleep"].update(success=2, suspended_s=12, monotonic_s=30)
        now["kernel"].update(mode="deep", entry_s=15, exit_s=20)
        return path, now

    def test_real_resume_required(self):
        path, now = self.baseline()
        self.assertIn("8.00s", platform._compare(path, "deep", now))
        for group, key, val in (("sleep", "boot", "new"), ("sleep", "success", 1), ("sleep", "fail", 1),
                                ("sleep", "suspended_s", 4), ("kernel", "mode", "s2idle"),
                                ("kernel", "entry_s", 9), ("kernel", "exit_s", 11), ("input", "keyboard", False)):
            bad = copy.deepcopy(now)
            bad[group][key] = val
            with self.subTest(key=key), self.assertRaises(platform.Mismatch):
                platform._compare(path, "deep", bad)
        for key in ("usb", "outputs"):
            bad = copy.deepcopy(now)
            bad[key].clear()
            with self.assertRaises(platform.Mismatch):
                platform._compare(path, "deep", bad)

    def test_resume_with_deep_usb_paths(self):
        for port, addr in (("3-1.5.4.6", "5"), ("3-1.5.4.7", "6")):
            for key, value in (("idVendor", "2109"), ("idProduct", "2122"), ("authorized", "1"), ("devnum", addr)):
                _w(self.root, "/sys/bus/usb/devices/%s/%s" % (port, key), value)
        path, now = self.baseline()
        with mock.patch.object(platform, "_sleep", return_value=now["sleep"]):
            result = self.gate(before=path, kernel=now["kernel"])
            self.assertEqual(result["exit"], 0, result["checks"])
            os.rename(sysfs.root("/sys/bus/usb/devices/3-1.5.4.6"),
                      sysfs.root("/sys/bus/usb/devices/1-1.5.4.6"))
            _w(self.root, "/sys/bus/usb/devices/1-1.5.4.6/devnum", "9")
            result = self.gate(before=path, kernel=now["kernel"])
            self.assertEqual(result["exit"], 0, result["checks"])

    def test_resume_usb_changes(self):
        for old, new, expected in (
                (["1209:316d"], [], "removed: 1209:316d"),
                ([], ["046d:c52b"], "added: 046d:c52b"),
                (["2109:2122"] * 3 + ["1209:316d"], ["2109:2122", "046d:c52b"],
                 "removed: 1209:316d, 2x 2109:2122; added: 046d:c52b")):
            devices = {"1-%d" % i: {"product": p} for i, p in enumerate(old, 1)}
            with self.subTest(expected=expected), mock.patch.object(platform, "_usb", return_value=devices):
                path, now = self.baseline()
                now["usb"] = {"2-%d" % i: {"product": p} for i, p in enumerate(new, 1)}
                with self.assertRaises(platform.Mismatch) as error:
                    platform._compare(path, "deep", now)
                self.assertEqual(str(error.exception), "USB inventory changed (%s)" % expected)

    def test_invalid_usb_product_is_not_published(self):
        path, now = self.baseline()
        with open(path) as stream:
            doc = json.load(stream)
        doc["details"]["usb"]["1-2"]["product"] = "1209:316d\nprivate text"
        with open(path, "w") as stream:
            json.dump(doc, stream)
        with mock.patch.object(platform, "_sleep", return_value=now["sleep"]):
            result = self.gate(before=path, kernel=now["kernel"])
        self.assertEqual(result["exit"], 2)
        self.assertEqual({c["name"]: c["reason"] for c in result["checks"]}["resume"], "invalid USB product ID")
        self.assertNotIn("private text", json.dumps(result))

    def test_usb_reenumeration(self):
        path, now = self.baseline()
        with self.assertRaises(platform.Mismatch):
            platform._compare(path, "deep", now, "1-2")
        now["usb"]["1-2"]["address"] += 1
        self.assertIn("enumerated", platform._compare(path, "deep", now, "1-2"))

    def test_session(self):
        _w(self.root, "/proc/cpuinfo", "Features : fp asimd sme")
        _w(self.root, "/proc/72/maps", "/private/Proton 9/ntdll.dll\n/d3d12.dll\n/libvulkan.so")
        with mock.patch("os.geteuid", return_value=os.getuid()), \
                mock.patch.object(session_gate, "_process", side_effect=[(5, 4), (5, 6), (5, 6), (6, 9)]), \
                mock.patch("time.sleep"):
            state = session_gate._evidence(72)
            self.assertTrue(all(state[k] for k in ("proton", "wine", "vulkan", "graphics")))
            self.assertNotIn("private", json.dumps(state))
            self.assertFalse(session_gate._evidence(72))


class MesaSessionTests(GateTestBase):
    def setUp(self):
        super().setUp()
        _w(self.root, "/usr/lib/libgallium-27.0.0-devel.so", "")
        _w(self.root, "/proc/self/mountinfo", "44 1 0:36 /root / rw - btrfs /dev/test rw")
        read = sysfs.read

        def fixture(path, **kwargs):
            if path.startswith("/proc/self/fdinfo/"):
                return "mnt_id:\t44\nino:\t42"
            return read(path, **kwargs)

        patch = mock.patch.object(sysfs, "read", fixture)
        patch.start()
        self.addCleanup(patch.stop)
        self.host = "1000-2000 r-xp 00000000 00:24 42 /private alias/libgallium-27.0.0-devel.so"
        self.other = "3000-4000 r-xp 00000000 01:ff 42 /private bundle/libgallium-26.2.5.so (deleted)"

    def test_file_identity_not_path(self):
        for maps, expected in ((self.host, "host"), (self.other, "different"),
                               (self.host + "\n" + self.other, "different"),
                               (self.host.replace("42 /private alias", "43 /usr/lib"), "different")):
            with self.subTest(expected=expected):
                self.assertEqual(session_gate._mesa_mappings(maps), {"gallium": expected})
        egl = "3000-4000 r-xp 00000000 01:ff 42 /usr/lib/libEGL_mesa.so.0.0.0"
        _w(self.root, "/usr/lib/libEGL_mesa.so.0.backup", "")
        self.assertEqual(session_gate._mesa_mappings(egl), {"egl": "unknown"})
        self.assertEqual(session_gate._mesa_mappings(egl + ".backup"), {})

    def test_mesa_gate(self):
        for maps, code in ((self.host, 0), (self.other, 1), ("no Mesa", 1)):
            with self.subTest(code=code), mock.patch("os.geteuid", return_value=1000), \
                    mock.patch.object(session_gate, "timed", return_value=({"mesa": session_gate._mesa_mappings(maps)}, None)):
                doc = session_gate.gate_session(Machine(), "mesa", 72, redactor=self._redactor())
                self.assertEqual(doc["exit"], code, doc["checks"])
                self.assertNotIn("private", json.dumps(doc))

    def test_truncated_maps_cannot_pass(self):
        _w(self.root, "/proc/72/maps", self.host + "\n")
        with open(sysfs.root("/proc/72/maps"), "ab") as stream:
            stream.truncate(8 * 1024 * 1024 + 1)
        with mock.patch("os.geteuid", return_value=os.getuid()), \
                mock.patch.object(session_gate, "_process", return_value=(5, 4)):
            self.assertFalse(session_gate._evidence(72, True))

    def test_mesa_process_identity(self):
        _w(self.root, "/proc/72/maps", self.host)
        with mock.patch("os.geteuid", return_value=os.getuid()), \
                mock.patch.object(session_gate, "_process", side_effect=[(5, 4), (5, 4), (5, 4), (6, 4)]):
            self.assertEqual(session_gate._evidence(72, True), {"mesa": {"gallium": "host"}})
            self.assertFalse(session_gate._evidence(72, True))
        with mock.patch("os.geteuid", return_value=os.getuid() + 1):
            self.assertFalse(session_gate._evidence(72, True))


class WorkloadTests(unittest.TestCase):
    def test_vaapi_requires_five_downloads(self):
        for count in (0, 4, 5):
            output = "0, 1, 2, 3, 4, 0x12345678\n" * count
            with mock.patch.object(gates, "_run_cmd", side_effect=[(0, "", "", None), (0, output, "", None)]) as run:
                status, _ = gates._va_decode("ffmpeg", "/dev/dri/renderD128", "av1", 3)
                self.assertEqual(status, "pass" if count == 5 else "fail")
                self.assertIn("hwdownload,format=nv12", run.call_args.args[0])
                self.assertFalse(os.path.exists(run.call_args_list[0].args[0][-1]))

    def test_vulkaninfo_is_not_a_workload(self):
        with mock.patch("shutil.which", side_effect=lambda name: name if name == "vulkaninfo" else None):
            self.assertIsNone(gates._pick_gpu_workload(None)[0])

    def test_compute_counter(self):
        with mock.patch.object(gates.gpu, "driver_attrs", return_value={}), \
                mock.patch.object(gates.gpu, "fdinfo_clients", return_value=[]), \
                mock.patch.object(sysfs, "read_timeout", return_value="compute: count 9 prefixes 9 busy_us 850 max_us 44"):
            sample = gates._gpu_sample({"path": "/gpu", "driver": "aurora-g16"})
            self.assertEqual(sample["compute_ns"], 850000)
        self.assertNotEqual(glload.expected(0), glload.expected(1))


class ShippingCli(GateTestBase):
    def test_combined_exit(self):
        from aurora_diag import cli
        import io
        stream = io.StringIO()
        ok = {"checks": [gates._row("stub", "pass", "ok")]}
        with mock.patch.object(gates, "gate_gpu_scale", return_value=ok), \
                mock.patch.object(gates, "gate_video", return_value=ok), \
                mock.patch.object(gates, "gate_display", return_value=ok), \
                mock.patch.object(gates, "gate_power", return_value=ok), \
                mock.patch.object(platform, "_kernel", return_value={}), \
                mock.patch("sys.stdout", stream):
            rc = cli.main(["gate", "shipping", "--require-output", "dcp:DP:3840x2160@120", "--json"])
        self.assertEqual(rc, 2)
        doc = json.loads(stream.getvalue())
        self.assertEqual(doc["gate"], "shipping")
        self.assertEqual(doc["gates"]["platform"]["exit"], 2)
        self.assertEqual(len(doc["gates"]), 5)
