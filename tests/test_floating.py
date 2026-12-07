import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS
from navdesk.floating import FloatingApi, FloatingWindow


class Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self


class FakeWindow:
    def __init__(self):
        self.events = SimpleNamespace(**{name: Event() for name in ("minimized", "restored", "maximized", "closed", "shown", "closing")})
        self.show, self.hide, self.restore, self.destroy, self.run_js, self.minimize = (Mock() for _ in range(6))


class FloatingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.desktop = DesktopApi(self.temp.name)
        self.main, self.widget = FakeWindow(), FakeWindow()
        with patch("navdesk.floating.webview.create_window", return_value=self.widget) as factory:
            self.controller = FloatingWindow(self.desktop, self.main)
            self.options = factory.call_args.kwargs
        self.desktop._window = self.main
        self.desktop._floating = self.controller
        self.bridge = FloatingApi(self.desktop, self.controller)

    def test_widget_is_hidden_fixed_size_topmost_and_frameless(self):
        self.assertTrue(self.options["hidden"])
        self.assertTrue(self.options["on_top"])
        self.assertTrue(self.options["frameless"])
        self.assertFalse(self.options["resizable"])
        self.assertFalse(self.options["easy_drag"])
        self.assertEqual((self.options["width"], self.options["height"]), (324, 404))
        self.assertEqual(self.main.events.minimized.handlers, [])
        self.assertIn(self.controller._on_restored, self.main.events.restored.handlers)
        self.assertIn(self.controller._on_restored, self.main.events.maximized.handlers)

    def test_widget_action_uses_current_form_without_saving_or_stopping(self):
        values = {**DEFAULTS, "label": "draft_nav", "fps": 60, "password": "never-store-this"}
        job = self.desktop._new_job("record fixture", "recorder")
        with patch.object(self.desktop._screen, "stop") as stop:
            self.assertTrue(self.desktop.show_widget(values)["ok"])
        self.main.minimize.assert_called_once()
        self.assertTrue(self.controller.visible)
        self.widget.show.assert_called_once()
        self.widget.run_js.assert_called_once()
        stop.assert_not_called()
        self.assertFalse(job["cancel"].is_set())
        self.assertEqual(self.controller.settings()["label"], "draft_nav")
        self.assertNotIn("password", self.controller.settings())
        self.assertFalse(self.desktop._settings.path.exists())
        self.assertEqual(self.desktop._settings.value["label"], "a2_nav")
        returned = self.controller.settings()
        returned["presets"].clear()
        self.assertTrue(self.controller.settings()["presets"])

    def test_invalid_form_does_not_minimize_or_replace_latest_draft(self):
        self.controller.update_settings({**DEFAULTS, "label": "previous_draft"})
        self.assertFalse(self.desktop.show_widget(None)["ok"])
        self.assertFalse(self.controller.visible)
        self.main.minimize.assert_not_called()
        self.widget.show.assert_not_called()
        self.assertEqual(self.controller.settings()["label"], "previous_draft")

    def test_normal_minimize_hides_widget_without_saving_or_stopping(self):
        self.controller.visible = True
        job = self.desktop._new_job("record fixture", "recorder")
        with patch.object(self.desktop._screen, "stop") as stop:
            self.assertTrue(self.desktop.minimize_window()["ok"])
        self.main.minimize.assert_called_once()
        self.widget.hide.assert_called_once()
        self.widget.show.assert_not_called()
        self.assertFalse(self.controller.visible)
        self.assertFalse(self.desktop._settings.path.exists())
        self.assertFalse(job["cancel"].is_set())
        stop.assert_not_called()

    def test_native_minimize_never_opens_widget(self):
        self.main.minimize()
        for handler in self.main.events.minimized.handlers:
            handler()
        self.widget.show.assert_not_called()
        self.assertFalse(self.controller.visible)

    def test_restore_hides_widget_and_selects_page_without_stopping(self):
        job = self.desktop._new_job("record fixture", "recorder")
        self.controller.visible = True
        self.controller.restore("monitor")
        self.assertFalse(self.controller.visible)
        self.widget.hide.assert_called_once()
        self.main.restore.assert_called_once()
        self.main.show.assert_called_once()
        self.assertIn('"monitor"', self.main.run_js.call_args.args[0])
        self.assertFalse(job["cancel"].is_set())
        self.controller._on_restored()
        self.assertFalse(self.controller.visible)
        self.assertFalse(self.bridge.restore("unsafe()")["ok"])

    def test_widget_close_returns_to_main_instead_of_quitting(self):
        with patch("navdesk.floating.threading.Thread") as thread:
            self.assertFalse(self.controller._on_widget_closing())
            self.assertEqual(thread.call_args.kwargs["target"], self.controller.restore)
            thread.return_value.start.assert_called_once()
        self.assertFalse(self.desktop._closing)
        self.controller._on_closed()
        self.widget.destroy.assert_called_once()
        self.assertTrue(self.controller._on_widget_closing())
        self.assertFalse(self.controller.visible)
        self.assertFalse(self.desktop.show_widget(DEFAULTS)["ok"])
        self.widget.show.assert_not_called()

    def test_hidden_widget_does_not_poll_monitor_or_preview(self):
        self.desktop.poll = Mock()
        self.assertEqual(self.bridge.poll(), {"ok": True, "data": {"visible": False}})
        self.desktop.poll.assert_not_called()

    def test_visible_poll_excludes_logs_images_and_history(self):
        self.controller.visible = True
        self.desktop._screen.snapshot = Mock(return_value={"status": "recording", "preview": "huge-image", "elapsed": 7})
        result = self.bridge.poll()
        self.assertTrue(result["ok"])
        data = result["data"]
        self.assertEqual(data["screen"]["elapsed"], 7)
        self.assertNotIn("preview", data["screen"])
        self.assertNotIn("history", data["monitor"])
        self.assertNotIn("events", data)
        self.assertNotIn("reports", data)
        self.assertEqual(len(data["scripts"]), 3)

    def test_start_reuses_existing_action_and_draft_settings(self):
        values = {**DEFAULTS, "label": "current", "screen_resolution": "720p"}
        self.controller.update_settings(values)
        for action, method in (("navigation", "start_recording"), ("screen", "start_screen"), ("monitor", "start_monitor")):
            with self.subTest(action=action), patch.object(self.desktop, method, return_value={"ok": True, "data": {"id": action}}) as start:
                self.assertEqual(self.bridge.execute(action), {"ok": True, "data": {"id": action}})
                start.assert_called_once_with(values)

    def test_script_start_and_stop_only_target_selected_script(self):
        with patch.object(self.desktop, "run_script", return_value={"ok": True, "data": {"id": "script"}}) as start:
            self.assertTrue(self.bridge.execute("script", "cruise_path")["ok"])
            self.assertEqual(start.call_args.args[0], "cruise_path")
        first = self.desktop._new_job("one", "script")
        first["script_id"] = "navigation"
        second = self.desktop._new_job("two", "script")
        second["script_id"] = "cruise_path"
        self.assertTrue(self.bridge.execute("stop-script", "cruise_path")["ok"])
        self.assertFalse(first["cancel"].is_set())
        self.assertTrue(second["cancel"].is_set())
        self.assertEqual(second["status"], "stopping")

    def test_stop_respects_cleanup_and_export_and_does_not_touch_other_tasks(self):
        recorder = self.desktop._new_job("recorder", "recorder")
        monitor = self.desktop._new_job("monitor", "monitor")
        self.bridge.execute("stop-navigation")
        self.assertTrue(recorder["cancel"].is_set())
        self.assertFalse(monitor["cancel"].is_set())
        monitor["status"] = "exporting"
        self.assertEqual(self.bridge.execute("stop-monitor"), {"ok": True, "data": None})
        self.assertFalse(monitor["cancel"].is_set())
        self.assertEqual(monitor["status"], "exporting")

    def test_errors_and_shutdown_are_not_reported_as_success(self):
        with patch.object(self.desktop, "start_screen", return_value={"ok": False, "error": "already recording"}):
            self.assertFalse(self.bridge.execute("screen")["ok"])
        self.assertFalse(self.bridge.execute("unknown")["ok"])
        self.desktop._closing = True
        self.assertFalse(self.desktop.show_widget(DEFAULTS)["ok"])
        self.main.minimize.assert_not_called()
        self.widget.show.assert_not_called()
        with patch.object(self.desktop, "start_screen") as start:
            self.assertFalse(self.bridge.execute("screen")["ok"])
            start.assert_not_called()

    def test_window_actions_require_initialized_windows(self):
        self.desktop._window = None
        self.assertFalse(self.desktop.minimize_window()["ok"])
        self.assertFalse(self.desktop.show_widget(DEFAULTS)["ok"])
        self.desktop._window = self.main
        self.desktop._floating = None
        self.assertFalse(self.desktop.show_widget(DEFAULTS)["ok"])
        self.main.minimize.assert_not_called()


if __name__ == "__main__":
    unittest.main()
