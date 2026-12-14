"""Mac model tests use synthetic input only and run on both platforms."""
import copy
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import mac_model as m
from mac_sidebar import configuration
from sidebar_data import parse_usage, validate_config


def config():
    return validate_config({"version": 1, "items": [
        {"id": "gpt", "label": "GPT", "type": "opencodex_today", "provider": "openai"},
        {"id": "weekly_quota", "label": "周额度", "type": "weekly_quota"}]})


def balance(now, role="main"):
    return {"remaining": 72, "quotaAccount": role, "resetsAt": now+86400, "updatedAt": now,
            "fiveHour": {"remaining": 53, "resetsAt": now+300}}


class PlacementTests(unittest.TestCase):
    def test_active_visible_host_only(self):
        window = {"kCGWindowOwnerPID": 10, "kCGWindowLayer": 0,
                  "kCGWindowBounds": {"X": -1450, "Y": -250, "Width": 1320, "Height": 820}}
        rows = [dict(window, kCGWindowOwnerPID=11), dict(window, kCGWindowLayer=1),
                dict(window, kCGWindowAlpha=0), dict(window, kCGWindowBounds={}),
                dict(window, kCGWindowBounds=dict(window["kCGWindowBounds"], Width=99)),
                dict(window, kCGWindowBounds=dict(window["kCGWindowBounds"], Y=float("nan")))]
        self.assertIsNone(m.front_window(rows, 10, 900))
        self.assertIsNone(m.front_window(rows+[window], 10, 900))
        self.assertEqual(m.front_window(rows[:4]+[window], 10, 900), m.Rect(-1450, 330, 1320, 820))

    def test_compact_dialog_and_traffic_lights_are_not_covered(self):
        screen = m.Rect(0, 0, 1440, 900)
        host = m.Rect(12, 60, 320, 650)
        self.assertIsNone(m.panel_frame(host, [screen], m.Preferences(), 220))
        for dx in (-2000, 0, 2000):
            frame = m.panel_frame(host, [screen], m.Preferences(dx=dx), 92)
            self.assertGreaterEqual(frame.x, host.x+86)
            self.assertLessEqual(frame.x+frame.w, host.x+host.w-86)
        rows = [{"kCGWindowOwnerPID": 34, "kCGWindowLayer": 0,
                 "kCGWindowBounds": {"X": 0, "Y": 0, "Width": w, "Height": h}}
                for w,h in [(220, 145), (1000, 670)]]
        self.assertIsNone(m.front_window(rows, 34, 900))

    def test_largest_intersection_and_clamped_offsets(self):
        screens = [m.Rect(-1450, 80, 1450, 900), m.Rect(0, 45, 1400, 820)]
        host = m.Rect(-230, -100, 1180, 1200)
        for pos in m.POSITIONS:
            for dx in (-2000, 0, 2000):
                for dy in (-2000, 0, 2000):
                    result = m.panel_frame(host, screens, m.Preferences(pos, dx, dy), 178)
                    if pos == "menu":
                        self.assertIsNone(result)
                    else:
                        self.assertEqual(result, result.intersect(screens[1]))
                        self.assertEqual(result, result.intersect(host))

    def test_direction_bounds_and_narrow_windows(self):
        screen = m.Rect(0, 0, 1000, 800)
        frame = lambda p: m.panel_frame(screen, [screen], p, 200)
        start = m.Preferences("top-center")
        self.assertEqual(frame(start), m.Rect(400, 765, 200, 26))
        self.assertEqual(frame(start.move(12, 8)), m.Rect(412, 757, 200, 26))
        self.assertIsNone(m.panel_frame(None, [screen], start, 200))
        self.assertIsNone(m.panel_frame(screen, [], start, 200))
        self.assertIsNone(m.panel_frame(screen, [screen], start, 990))
        self.assertEqual(start.move(-2012, 2024).dx, -2000)


class StateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.ocx = self.home/".opencodex"
        self.ocx.mkdir()
        for mock in (patch.object(Path, "home", return_value=self.home),
                     patch.dict(os.environ, {"CODEX_HOME": "", "OPENCODEX_HOME": ""})):
            mock.start()
            self.addCleanup(mock.stop)
        self.now = dt.datetime(2026, 5, 10, 12).timestamp()
        self.mon = m.Monitor(config(), "auto")

    def test_settings_are_distinct_validated_and_atomic(self):
        dest = self.home/"mac-settings.json"
        self.assertEqual(m.Preferences.load({"quotaAccount": "secondary"}, dest).account, "secondary")
        prefs = m.Preferences("bottom-left", 15, -2, "codex", True)
        prefs.save(dest)
        self.assertEqual(m.Preferences.load(config(), dest), prefs)
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            m.Preferences().save(dest)
        self.assertFalse(list(self.home.glob(".mac-prefs-*")))
        self.assertEqual(m.Preferences.load(config(), dest), prefs)
        for bad in ({"dx": True}, {"dy": 2001}, {"account": "pool"}, {"position": "injected"},
                    {"compact": 1}):
            with self.assertRaises(ValueError):
                m.Preferences(**bad)

    def test_legacy_mac_lost_weekly_item_is_recovered_without_writes(self):
        path = self.home/"sidebar-config.json"
        for items in ([], config()["items"][:1]):
            before = json.dumps({"version": 1, "items": items}).encode()
            path.write_bytes(before)
            self.assertTrue(m.Monitor(configuration(path), "auto").show_quota)
            self.assertEqual(path.read_bytes(), before)
        c = config()
        c["items"][1]["enabled"] = False
        mon = m.Monitor(c, "auto")
        mon.due["usage"] = float("inf")
        with patch.object(mon, "_start") as start:
            mon.tick()
            start.assert_not_called()
        self.assertFalse(m.display(mon, self.now).quota)

    def test_auto_never_falls_through_a_broken_selection(self):
        self.assertEqual(m.selection("auto")[0], "codex")
        self.assertEqual(m.selection("main")[0], "main")
        self.assertEqual(m.selection("secondary")[0], "secondary")
        (self.ocx/"config.json").write_text("{")
        self.assertEqual(m.selection("auto")[0], "auto")
        with patch("mac_codex.read_codex_quota") as native, self.assertRaises(ValueError):
            m.read_quota("auto")
        native.assert_not_called()
        with patch("mac_codex.read_codex_quota", return_value=balance(self.now, "codex")):
            self.assertEqual(m.read_quota("codex")["quotaAccount"], "codex")

    def test_selection_identity_is_required(self):
        (self.ocx/"config.json").write_text(json.dumps({
            "activeCodexAccountId": "poolA", "codexAccounts": [{"id": "poolA", "isMain": False}]}))
        data = dict(balance(self.now, "secondary"), quotaAccountKey=m.account_key("secondary", "poolB"))
        with patch.object(m, "fetch_quota", return_value=data):
            with self.assertRaises(ValueError):
                m.read_quota("auto")
            data["quotaAccountKey"] = m.account_key("secondary", "poolA")
            self.assertEqual(m.read_quota("secondary"), data)

    def test_late_result_discarded_after_account_change(self):
        self.mon.select("auto")
        first = self.mon.generation
        self.mon.quota = balance(self.now, "codex")
        self.mon.pending.add("quota")
        self.mon.results.put(("quota", first, self.mon.quota, None))
        (self.ocx/"config.json").write_text("{}")
        with patch.object(self.mon, "_start") as start:
            self.mon.tick()
            self.assertIsNone(self.mon.quota)
            self.assertIn("quota", [c.args[0] for c in start.call_args_list])
        self.assertNotIn("72%", m.display(self.mon, self.now).status)

    def test_same_selection_rewrites_do_not_discard_valid_results(self):
        path = self.ocx/"config.json"
        path.write_text("{}")
        self.mon.select("auto")
        generation = self.mon.generation
        data = balance(self.now)
        self.mon.results.put(("quota", generation, data, None))
        with patch.object(m.time, "time", return_value=self.now), patch.object(self.mon, "_start"):
            for i in range(12):
                path.write_text(json.dumps({"unrelated": i}))
                self.mon.tick()
                self.assertEqual(self.mon.generation, generation)
                self.assertIs(self.mon.quota, data)
        (self.ocx/"codex-quota-cache.json").write_text('{"mainPolicyQuota":{"identityKey":"next"}}')
        self.mon.select("auto")
        self.assertIsNone(self.mon.quota)
        self.assertEqual(self.mon.generation, generation+1)

    def test_manual_read_cannot_postpone_gateway_deadline_or_hide_failure(self):
        (self.ocx/"config.json").write_text("{}")
        self.mon.select("auto")
        data = dict(balance(self.now), _refresh={"due": 300, "failed": False})
        with patch.object(m.time, "time", return_value=self.now), patch.object(self.mon, "_start"), \
                patch.object(m.time, "monotonic", return_value=299):
            self.mon.refresh()
            self.mon.results.put(("quota", self.mon.generation, data, None))
            self.mon.tick()
            self.assertEqual(self.mon.due["quota"], 300)
            data["_refresh"] = {"due": 315, "failed": True}
            self.mon.results.put(("quota", self.mon.generation, data, None))
            self.mon.tick()
            self.assertEqual(self.mon.due["quota"], 315)
            self.assertIn("72% *", m.display(self.mon, self.now).status)

    def test_parallel_reads_do_not_repeat_or_disclose_exceptions(self):
        gate = threading.Event()
        entered = threading.Event()

        def delayed(_):
            entered.set()
            gate.wait(3)
            raise RuntimeError("private-account-and-token")

        with patch.object(m, "read_quota", side_effect=delayed) as get, \
                patch.object(m, "fetch_usage", side_effect=FileNotFoundError) as usage:
            self.mon.tick()
            self.assertTrue(entered.wait(2))
            item = self.mon.results.get(timeout=2)
            self.mon.results.put(item)
            self.mon.tick()
            self.assertIn("usage", self.mon.errors)
            self.mon.refresh()
            self.mon.tick()
            gate.set()
            result = self.mon.results.get(timeout=2)
            self.mon.results.put(result)
            self.mon.tick()
            self.assertEqual(get.call_count, 1)
            self.assertEqual(usage.call_count, 1)
            self.assertIn("quota", self.mon.errors)
            self.assertNotIn("private-", str(m.display(self.mon, self.now)))

    def test_separate_quota_and_usage_expiry(self):
        self.mon.quota = balance(self.now)
        self.mon.usage = parse_usage({"range": "today", "generatedAt": self.now*1000,
            "providers": [{"provider": "openai", "totalTokens": 3245, "requests": 3,
                            "reportedRequests": 1}]})
        view = m.display(self.mon, self.now)
        self.assertIn("72%", view.status)
        self.assertIn("53%", str(view.details))
        self.assertIn("部分上报", str(view.details))
        self.assertEqual(view.tokens, ("GPT 3K *",))
        self.mon.errors.update(usage="离线", quota="离线")
        stale = m.display(self.mon, self.now+900)
        self.assertIn("72% *", stale.status)
        self.assertNotIn("53%", str(stale.details))
        self.assertIn("3K", str(stale.tokens))
        expired = m.display(self.mon, self.now+901)
        self.assertNotIn("72%", str(expired))
        self.assertNotIn("3K", str(expired))
        self.assertNotIn("上次读数", str(expired))
        self.mon.quota["resetsAt"] = self.now
        self.assertEqual(m.display(self.mon, self.now).quota, "周剩 —")

    def test_daily_rollover_unknowns_and_disabled_items(self):
        self.mon.usage = parse_usage({"range": "today", "generatedAt": self.now*1000,
            "providers": [{"provider": "openai", "totalTokens": 0, "requests": 3, "reportedRequests": 0}]})
        self.assertEqual(m.display(self.mon, self.now).tokens, ("GPT —",))
        self.mon.usage["providers"]["openai"].update(totalTokens=21, reportedRequests=None)
        self.assertEqual(m.display(self.mon, self.now).tokens, ("GPT 21",))
        self.assertEqual(m.display(self.mon, self.now+86400).tokens, ("GPT —",))
        self.mon.config["items"][0]["enabled"] = False
        self.assertFalse(m.display(self.mon, self.now).tokens)

    def test_dynamic_providers_do_not_rewrite_source(self):
        original = copy.deepcopy(self.mon.config)
        self.mon.due["usage"] = float("inf")
        self.mon.select("auto")
        report = parse_usage({"range": "today", "generatedAt": self.now*1000,
                              "providers": [{"provider": "local", "totalTokens": 320}]})
        self.mon.results.put(("usage", self.mon.generation, report, None))
        with patch.object(self.mon, "_start"):
            self.mon.tick()
        self.assertEqual(len(self.mon.config["items"]), 3)
        self.assertIn("local 320", m.display(self.mon, self.now).tokens)
        self.assertEqual(original, config())
        self.assertTrue(any(i["type"] == "weekly_quota" for i in self.mon.config["items"]))


if __name__ == "__main__":
    unittest.main()
