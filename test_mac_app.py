"""Offline UI contract tests. Run --smoke-test on Mac for actual Cocoa objects."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import mac_app as app
from mac_model import Preferences, Rect
from test_mac_model import config


def fake_frame(x, y, w, h):
    return SimpleNamespace(origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h))


class FakeLabel:
    def setStringValue_(self, value):
        self.text = value

    def stringValue(self):
        return self.text

    def frame(self):
        return fake_frame(0, 0, len(self.text)*9, 16)

    def sizeToFit(self):
        pass

    def setTextColor_(self, color):
        self.color = color

    def setFrameOrigin_(self, origin):
        self.origin = origin


class AppTests(unittest.TestCase):
    def make(self):
        ui = app.Companion.__new__(app.Companion)
        ui.kit, ui.quartz, ui.target = MagicMock(), MagicMock(), Mock()
        ui.prefs = Preferences()
        ui.demo = False
        ui.panel = MagicMock()
        ui.panel.isVisible.return_value = False
        ui.fields = [FakeLabel(), FakeLabel()]
        ui.last_panel = ui.rendered = None
        ui.tracking = False
        ui.next_read = 0
        ui.warning = ""
        ui.status = Mock()
        ui.monitor = Mock()
        return ui

    def test_only_the_supported_front_app_triggers_bounds_query(self):
        ui = self.make()
        process = ui.kit.NSWorkspace.sharedWorkspace.return_value.frontmostApplication.return_value
        process.bundleIdentifier.return_value = "com.test.editor"
        process.localizedName.return_value = "ChatGPT"
        self.assertEqual(app.host_bounds(ui.kit, ui.quartz), (None, [], []))
        ui.quartz.CGWindowListCopyWindowInfo.assert_not_called()
        for bundle in ("com.openai.chat", "com.openai.ChatGPT", "com.openai.codex"):
            self.assertTrue(app.is_host(bundle, None))
        self.assertFalse(app.is_host("com.openai.chat.helper", "ChatGPT"))
        self.assertTrue(app.is_host(None, "Codex"))
        self.assertFalse(app.is_host(None, "OpenCodex"))
        process.bundleIdentifier.return_value = "com.openai.chat"
        process.processIdentifier.return_value = 102
        screen = MagicMock()
        screen.frame.return_value = fake_frame(0, 0, 1200, 800)
        screen.visibleFrame.return_value = fake_frame(0, 20, 1200, 754)
        ui.kit.NSScreen.screens.return_value = [screen]
        ui.quartz.CGWindowListCopyWindowInfo.return_value = [{
            "kCGWindowOwnerPID": 102, "kCGWindowLayer": 0,
            "kCGWindowBounds": {"X": 15, "Y": 40, "Width": 980, "Height": 705}}]
        self.assertEqual(app.host_bounds(ui.kit, ui.quartz),
                         (Rect(15, 55, 980, 705), [Rect(0, 20, 1200, 754)], []))

    def test_layer_three_panel_cannot_be_covered(self):
        ui = self.make()
        obstacles = []
        rows = [{"kCGWindowOwnerPID": 1, "kCGWindowLayer": layer,
                 "kCGWindowBounds": {"X": x, "Y": 0, "Width": w, "Height": h}}
                for layer,x,w,h in [(3, 610, 220, 145), (0, 0, 900, 700)]]
        host = app.front_window(rows, 1, 700, obstacles)
        ui.place(app.DEMO, host, [host], obstacles)
        ui.panel.orderOut_.assert_called_once()
        ui.panel.orderFrontRegardless.assert_not_called()
        ui.place(app.DEMO, host, [host], [Rect(10, 20, 180, 120)])
        ui.panel.orderFrontRegardless.assert_called_once()

    def test_shrinks_to_fit_then_hides_without_moving_pointer(self):
        ui = self.make()
        host = Rect(0, 0, 900, 700)
        ui.place(app.DEMO, host, [host])
        self.assertIn("2M", ui.fields[1].text)
        self.assertIn("354K", ui.fields[1].text)
        ui.panel.orderFrontRegardless.assert_called_once()
        ui.place(app.DEMO, host, [host])
        ui.panel.setFrame_display_.assert_called_once()
        ui.place(app.DEMO, Rect(0, 0, 270, 700), [host])
        self.assertEqual(ui.fields[1].text, "")
        self.assertIn("72%", ui.fields[0].text)
        ui.place(app.DEMO, None, [])
        ui.panel.orderOut_.assert_called_once_with(None)

    def test_menu_actions_move_and_reset_without_account_queries(self):
        ui = self.make()
        ui.tick = Mock()
        with patch.object(Preferences, "save") as save:
            ui.build_menu(app.DEMO)
            def click(action):
                ui.choose(next(k for k, v in ui.actions.items() if v == action))
            click(("move", (-12, 0)))
            self.assertEqual(ui.prefs.dx, -12)
            click(("position", "bottom-left"))
            self.assertEqual(ui.prefs, Preferences("bottom-left"))
            click(("compact", True))
            self.assertTrue(ui.prefs.compact)
            ui.monitor.select.assert_not_called()
            click(("account", "codex"))
            ui.monitor.select.assert_called_once_with("codex")
            click(("refresh", None))
            ui.monitor.refresh.assert_called_once()
            self.assertEqual(save.call_count, 4)
            self.assertEqual(ui.prefs.position, "bottom-left")

    def test_menu_only_skips_window_list_and_never_reads_for_demo(self):
        ui = self.make()
        ui.demo = True
        ui.prefs = Preferences("menu")
        with patch("mac_app.host_bounds", side_effect=AssertionError), \
                patch.object(Preferences, "save", side_effect=AssertionError):
            ui.tick()
            self.assertNotIn(("account", "main"), ui.actions.values())
            ui.choose(next(k for k, v in ui.actions.items() if v == ("compact", True)))
        ui.monitor.tick.assert_not_called()
        ui.status.button.return_value.setTitle_.assert_called_with(app.DEMO.status)
        ui.panel.orderOut_.assert_called()
        self.assertIsNone(ui.warning or None)

    def test_lost_permission_or_failed_window_query_preserves_status(self):
        ui = self.make()
        ui.demo = True
        with patch("mac_app.host_bounds", side_effect=RuntimeError):
            ui.tick()
            ui.panel.orderOut_.assert_called_once()
            ui.status.setMenu_.assert_called_once()
            ui.tracking = True
            ui.tick()
            ui.status.setMenu_.assert_called_once()

    def test_compact_tint_and_persistence_failure_are_independent(self):
        ui = self.make()
        ui.prefs = Preferences(compact=True)
        host = Rect(20, 20, 1900, 1030)
        ui.place(replace(app.DEMO, low=True), host, [host])
        self.assertEqual(ui.fields[1].text, "")
        ui.kit.NSColor.systemOrangeColor.assert_called_once()
        ui.build_menu(app.DEMO)
        ui.tick = Mock()
        with patch.object(Preferences, "save", side_effect=PermissionError):
            ui.choose(next(k for k, v in ui.actions.items() if v == ("position", "menu")))
        self.assertEqual(ui.prefs.position, "menu")
        self.assertTrue(ui.warning)

    def test_constructs_click_through_panel_and_keeps_it_nonactivating(self):
        kit = MagicMock()
        kit.NSWindowStyleMaskNonactivatingPanel = 128
        view = app.Companion(kit, MagicMock(), Mock(), config(), Preferences())
        create = kit.NSPanel.alloc.return_value.initWithContentRect_styleMask_backing_defer_
        self.assertEqual(create.call_args.args[1], 128)
        view.panel.setIgnoresMouseEvents_.assert_called_once_with(True)
        view.panel.makeKeyAndOrderFront_.assert_not_called()


if __name__ == "__main__":
    unittest.main()
