# SPDX-License-Identifier: MIT
"""The dashboard on a made-up capture: refresh, scrolling, redaction."""

import contextlib
import copy
import html
import io
import json
import os
import re
import tempfile
import unittest
from unittest import mock

try:
    from textual.coordinate import Coordinate
    from textual.widgets import DataTable, TabbedContent
    from aurora_diag.tui_textual import Dash
except ImportError:
    Dash = None

from aurora_diag import comparison, services


def capture():
    rows = [dict(id="temp.test.%d" % i, cat="temp", dev="test", attr="temp_input", value=40 + i / 10,
                 unit="C", label="sensor %d" % i, writable=False) for i in range(100)]
    devices = [dict(node="/dev/accel/accel%d" % i, name="accel%d" % i, driver="ane", node_present=True,
                    generation="H13", firmware_version="1.2.3", firmware_source="firmware_version",
                    client_count=0, clients_complete=True, performance_level="0", power_state="suspended",
                    wedged=0, counters={"jobs": 20, "busy_ns": 2000}, error_counters={"faults": 0},
                    last_benchmark=None) for i in range(4)]
    return dict(schema="aurora-diag/dashboard", version=1, host="synthetic", kernel="test",
                machine=dict(model="Synthetic Mac", soc="test", compatible=["apple,j616s"]),
                readings=rows, fans=[], hottest=[None, None], log=[],
                slow=dict(ane={"devices": devices},
                          comparison=comparison.build({"compatible": ["apple,j616s"]}, [], {}, {"devices": []})))


@unittest.skipIf(Dash is None, "Textual is optional; install it to run dashboard regressions")
class TestDashboardScroll(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_preserves_scroll_cursor_and_rows(self):
        app = Dash(capture=capture())
        async with app.run_test(size=(140, 20)) as pilot:
            for tab, table in (("sensors", "t-sensors"), ("ane", "t-ane"), ("compare", "t-compare")):
                app.query_one(TabbedContent).active = "tab-" + tab
                await pilot.pause(0.1)
                t = app.query_one("#" + table, DataTable)
                if tab == "compare":
                    self.assertEqual(t.get_cell_at(Coordinate(13, 3)), "0.302 ms")
                t.move_cursor(row=4, scroll=False)
                t.scroll_to(0, max(1, t.max_scroll_y // 2), animate=False)
                await pilot.pause(0.1)
                before = (t.scroll_y, t.cursor_row, t.row_count)
                self.assertGreater(before[0], 0, tab)
                for i in range(3):
                    slow = copy.deepcopy(app.data["slow"])
                    slow["ane"]["devices"][0]["performance_level"] = str(i)
                    slow["comparison"]["rows"][0]["linux"] = i
                    app.apply_slow(slow)
                    app.apply_fast(dict(readings=copy.deepcopy(app.data["readings"]), fans=[], hottest=[None, None]))
                    await pilot.pause(0.05)
                self.assertEqual((t.scroll_y, t.cursor_row, t.row_count), before, tab)

    async def test_refresh_changes_the_colour_of_a_cell(self):
        app = Dash(capture=capture())
        async with app.run_test(size=(140, 20)) as pilot:
            for files, color in (([], "orange"), (["state"], "green"), ([], "orange")):
                app.apply_slow(dict(app.data["slow"], services={"touchid": {"sep_state_files": files}}))
                await pilot.pause(0.05)
                t = app.query_one("#t-services", DataTable)
                chip = next(r[0] for r in map(t.get_row_at, range(t.row_count)) if r[1] == "SEP host state files")
                self.assertIn(color, str(chip.style))

    async def test_services_tab_shows_the_speaker_verdict(self):
        stopped = {"v2": "inactive", "speakersafetyd": "inactive", "service": "inactive", "k114": "inactive"}
        app = Dash(capture=capture())
        async with app.run_test(size=(140, 20)) as pilot:
            for change, color in (({"service": "active", "hottest_coil_C": 51.0, "state_age_s": 0.4}, "green"), ({"service": "active"}, "orange"),
                                  ({"service": "failed"}, "red"),
                                  ({"v2": "active", "v2_graph": "fail"}, "orange"), ({"v2": "active", "service": "active"}, "red"),
                                  ({"start": {"v2": "disabled"}}, "orange"), (dict.fromkeys(stopped), "orange")):
                sg = dict(stopped, **change)
                app.apply_slow(dict(app.data["slow"], services={"speakerguardd": sg}))
                await pilot.pause(0.05)
                t = app.query_one("#t-services", DataTable)
                level, name, text = t.get_row_at(t.row_count - 1)
                self.assertEqual((name, text), ("speaker protection", services.speaker_verdict(sg)[1]))
                self.assertIn(color, str(level.style), sg)

    async def test_device_added_preserves_view_and_old_capture_works(self):
        app = Dash(capture=capture())
        async with app.run_test(size=(140, 20)) as pilot:
            app.query_one(TabbedContent).active = "tab-ane"
            await pilot.pause(0.1)
            t = app.query_one("#t-ane", DataTable)
            t.move_cursor(row=5, scroll=False)
            t.scroll_to(0, 10, animate=False)
            await pilot.pause(0.1)
            before = (t.scroll_y, t.cursor_row)
            slow = copy.deepcopy(app.data["slow"])
            dev = copy.deepcopy(slow["ane"]["devices"][-1])
            dev.update(node="/dev/accel/accel9", name="accel9")
            slow["ane"]["devices"].append(dev)
            app.apply_slow(slow)
            await pilot.pause(0.1)
            self.assertEqual((t.scroll_y, t.cursor_row), before)
            app.apply_slow({})  # pre-ANE dashboard capture
            await pilot.pause(0.1)
            self.assertEqual(t.row_count, 1)


if __name__ == "__main__":
    unittest.main()


class TestRedact(unittest.TestCase):
    def test_redact_ssid_mac_host(self):
        from aurora_diag import dashboard
        cap = {"host": "labhost", "sections": {"radio": {"headline": "MyLabNet -50 dBm", "tables": [
            {"title": "Wi-Fi wlan0", "columns": ["field", "value"], "rows": [["SSID", "MyLabNet"], ["bss", "aa:bb:cc:dd:ee:ff"]]}]}},
               "log": ["labhost says hi"]}
        r = dashboard.redact(cap, "mbp")
        text = json.dumps(r)
        self.assertNotIn("MyLabNet", text)
        self.assertNotIn("aa:bb:cc", text)
        self.assertNotIn("labhost", text)
        self.assertIn("<wifi> -50 dBm", text)

    def test_host_name_is_redacted_by_default(self):
        from aurora_diag import dashboard
        cap = {"host": "labhost.lan", "kernel": "7.3.0-58.fc44.aurora.aarch64",
               "machine": {"model": "Apple Mac mini (M2, 2023)", "board": "apple,j473"},
               "readings": [{"id": "busy", "cat": "gpu", "value": 5}],
               "slow": {"gl": {"renderer": "Apple M2 (G14G B0)"}},
               "log": ['{"event":"snapshot","host":"labhost.lan","file":"labhost-7.3.json"}']}
        r = dashboard.redact(cap)
        self.assertEqual(r["host"], "<host>")
        self.assertEqual(r["log"], ['{"event":"snapshot","host":"<host>","file":"<host>-7.3.json"}'])
        cap["log"] = []  # there labhost would be an earlier name of these Macs
        # Names that are also in the kernel release, the model, the board, a reading's category or, with a capital, the GPU's name.
        for name in ("aurora", "arch", "mini", "j473", "gpu", "apple"):
            self.assertEqual(dashboard.redact(dict(cap, host=name)), dict(cap, host="<host>"), name)

    def test_names_and_addresses_inside_each_other(self):
        from aurora_diag import dashboard, sections

        def cap(host, ssid, tile, mac):
            return {"host": host, "cmdline": "systemd.hostname=%s ifname=wlan0:%s" % (host, mac),
                    "log": ['{"event":"snapshot","host":"%s","file":"%s-7.3.json"}' % (host, host)],
                    "radio": {"headline": tile + " -50 dBm", "tables": [{"title": "Wi-Fi wlan0", "rows": [["SSID", ssid]]}]}}
        for host, ssid in (("alice-home", "home"), ("Alices-MacBook", "MacBook"), ("home-server", "home"),
                           ("alices", "alices-iphone-hotspot"), ("aa", "MyLabNet"), ("labhost", "bb")):
            with self.subTest(host=host, ssid=ssid):
                self.assertEqual(dashboard.redact(cap(host, ssid, ssid[:sections.TILE_SSID], "aa:bb:cc:dd:ee:ff")),
                                 cap("<host>", "<wifi>", "<wifi>", "xx:xx:xx:xx:xx:xx"))

    def test_host_name_in_an_lvm_volume_group(self):
        from aurora_diag import dashboard
        cmdline = "root=/dev/mapper/fedora_alices--macbook-root ro rd.lvm.lv=fedora_alices-macbook/root"
        for host in ("alices-macbook", "Alices-MacBook.lan"):
            self.assertEqual(dashboard.redact({"host": host, "cmdline": cmdline})["cmdline"],
                             "root=/dev/mapper/fedora_<host>-root ro rd.lvm.lv=fedora_<host>/root", host)

    def test_names_in_log_lines(self):
        from aurora_diag import dashboard
        cap = {"host": "zeus", "radio": {"title": "Wi-Fi wlan0", "rows": [["SSID", 'Home "5G"']]}, "log": [json.dumps(r) for r in (
            {"host": "alices-macbook", "event": "snapshot", "file": "alices-macbook-7.3.json"},  # before the Mac was renamed
            {"host": "zeus", "event": "error", "error": 'failed:\nzeus is on Home "5G"'})]}
        self.assertEqual([json.loads(line) for line in dashboard.redact(cap)["log"]], [
            {"host": "<host>", "event": "snapshot", "file": "<host>-7.3.json"},
            {"host": "<host>", "event": "error", "error": "failed:\n<host> is on <wifi>"}])
        # The Log tab leaves out a line that is no JSON any more: a quote in --host must not break it.
        self.assertEqual(json.loads(dashboard.redact(cap, 'M4 Pro 14"')["log"][0])["file"], 'M4 Pro 14"-7.3.json')

    def test_empty_network_name(self):
        from aurora_diag import dashboard
        cap = {"host": "zeus", "cmdline": "ro quiet", "radio": {"title": "Wi-Fi wlan0", "rows": [["SSID", ""]]}, "log": []}
        self.assertEqual(dashboard.redact(cap), dict(cap, host="<host>"))

    def test_only_text_is_a_host_name(self):
        from aurora_diag import dashboard
        for host in (5, ["a"], None):
            with self.subTest(host=host):
                line = json.dumps({"event": "x", "host": host, "file": "zeus-7.3.json"}, separators=(",", ":"))
                self.assertEqual(dashboard.redact({"host": "zeus", "log": [line]})["log"], [line.replace("zeus", "<host>")])
                self.assertEqual(dashboard.redact({"host": host, "kernel": "7.3.0", "log": []}), {"host": "<host>", "kernel": "7.3.0", "log": []})

    def test_log_line_that_is_no_object(self):
        from aurora_diag import dashboard
        log = ['"zeus says hi"\n', '["zeus", 1]\n', "5\n", 'ost":"zeus","file":"zeus-7.3.json"}\n', None]
        self.assertEqual(dashboard.redact({"host": "zeus", "log": log})["log"],
                         ['"<host> says hi"\n', '["<host>", 1]\n', "5\n", 'ost":"<host>","file":"<host>-7.3.json"}\n', None])

    def test_login_names(self):
        from aurora_diag import dashboard

        def cap(user, host="<host>"):
            return {"host": host, "kernel": "7.3.0-58.fc44.aurora.aarch64",
                    "slow": {"services": {"user": [{"unit": "pipewire.service", "user": user}], "touchid": {"fprint_users": {user: 2}}},
                             "demos": [{"what": "a window with a cube", "detail": "aurora-try is not installed for the desktop user"}]},
                    "log": [json.dumps({"event": "start", "argv": ["tui", "--dump", "/home/%s/capture.json" % user]}, separators=(",", ":"))]}
        # Also names that are a word in the tool's own texts, in the kernel release, a single letter, or the host's.
        for user in ("alice", "user", "aurora", "a", "zeus"):
            with self.subTest(user=user):
                self.assertEqual(dashboard.redact(cap(user, "zeus")), cap("<user>"))

    def test_login_names_in_other_text(self):
        from aurora_diag import dashboard

        def cap(user, host, ssid):
            return {"host": host, "radio": {"title": "Wi-Fi wlan0", "rows": [["SSID", ssid]]},
                    "audio": {"title": "Default output (PipeWire, %s)" % user}, "sep": ["enrolled prints", '{"%s": 2}' % user],
                    "demos": [{"detail": "vkcube in %s's session" % user}],
                    "log": [json.dumps(r, separators=(",", ":")) for r in (
                        {"host": host, "event": "demo_start", "command": ["/usr/bin/vkcube"], "user": user},
                        {"host": host, "event": "snapshot", "file": "/run/media/%s/%s-%s.json" % (user, user, host)})]}
        for host, ssid in (("zeus", "MyLabNet"), ("alice-macbook", "alice-hotspot"), ("macbook-alice", "ali")):
            with self.subTest(host=host, ssid=ssid):
                self.assertEqual(dashboard.redact(cap("alice", host, ssid)), cap("<user>", "<host>", "<wifi>"))

    def test_login_names_of_people_not_logged_in(self):
        from aurora_diag import dashboard

        def cap(a, b, c, prints):
            return {"host": "<host>", "touchid": {"fprint_users": prints}, "sep": ["enrolled prints", '{"%s": 2, "%s": 1}' % (a, b)],
                    "log": [json.dumps({"event": "report", "files": ["/home/%s/x.json" % c, "/tmp/%s.txt" % c]}, separators=(",", ":"))]}
        self.assertEqual(dashboard.redact(cap("alice", "bob", "carol", {"alice": 2, "bob": 1})),
                         cap("<user>", "<user>", "<user>", {"<user>": 2, "<user 2>": 1}))

    def test_long_ssid_in_the_radio_tile(self):
        from aurora_diag import dashboard, sections, sysfs
        link = "Connected to aa:bb:cc:dd:ee:ff (on wlan0)\n\tSSID: MyLabNet-5GHz-Upstairs\n\tsignal: -50 dBm\n"
        with tempfile.TemporaryDirectory() as root, mock.patch.object(sysfs, "ROOT", root), \
             mock.patch.object(sections, "_run", lambda cmd, **kw: (0, link if cmd[-1] == "link" else "")):
            os.makedirs(os.path.join(root, "sys/class/net/wlan0/wireless"))
            radio = sections.radio()
        r = dashboard.redact({"host": "labhost", "sections": {"radio": radio}})
        self.assertEqual(r["sections"]["radio"]["headline"], "<wifi> -50 dBm")
        self.assertNotIn("MyLabNet", json.dumps(r))

    @unittest.skipIf(Dash is None, "Textual is optional; install it to render screenshots")
    def test_screenshot_shows_no_host_or_login_name(self):
        from aurora_diag import cli
        cap = dict(capture(), host="labhost", log=['{"event":"start","argv":["tui","--dump","/home/alice/capture.json"]}'])
        cap["machine"]["board"] = "apple,j616s"
        cap["slow"]["services"] = {"user": [{"unit": "pipewire.service", "active": "active", "user": "alice"}],
                                   "touchid": {"fprint_users": {"alice": 2}}}
        text = ""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "capture.json")
            with open(path, "w") as f:
                json.dump(cap, f)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cli.main(["--log", os.devnull, "screenshot", path, "-o", d, "--tab", "services,log"])
            svgs = out.getvalue().splitlines()
            for svg in svgs:
                with open(svg, encoding="utf-8") as f:
                    text += html.unescape(re.sub(r"<[^>]*>", "", f.read())).replace("\xa0", " ")
        self.assertEqual(re.findall(r"capture from (\S+)", text), ["<host>", "<host>"])
        self.assertEqual([os.path.basename(svg) for svg in svgs], ["apple-j616s-services.svg", "apple-j616s-log.svg"])
        for shown in ("pipewire.service (user <user>)", '{"<user>": 2}', "/home/<user>/"):
            self.assertIn(shown, text)
        self.assertNotIn("alice", text)
