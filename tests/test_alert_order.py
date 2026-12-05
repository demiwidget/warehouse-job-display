import ast
from pathlib import Path
from threading import Lock
import unittest
from unittest.mock import Mock, patch

from manager_app.server import create_app
from manager_app.state import ManagerState


def viewer_handlers():
    # Run the real queue handlers without depending on a desktop/Qt installation.
    path = Path(__file__).resolve().parents[1] / "pi_viewer.py"
    module = ast.parse(path.read_text(encoding="utf-8"))
    viewer = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == "ViewerWindow")
    handlers = {"handle_alert_result", "show_next_alert", "finish_current_alert"}
    viewer.bases = []
    viewer.body = [node for node in viewer.body if isinstance(node, ast.FunctionDef) and node.name in handlers]
    namespace = {"AlertDialog": Mock(), "QTimer": Mock()}
    exec(compile(ast.Module(body=[viewer], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["ViewerWindow"]


class AlertOrderTests(unittest.TestCase):
    def setUp(self):
        self.manager = ManagerState.__new__(ManagerState)
        self.manager.lock = Lock()
        self.manager.alerts = {}
        self.manager._last_alert_order = 0
        self.manager.log_activity = Mock()
        self.http = create_app(self.manager).test_client()
        self.viewer = viewer_handlers()()
        self.viewer.pending_alerts = []
        self.viewer.clearing_alerts = False
        self.viewer.maintenance_enabled = False
        self.viewer.remote_alert_queue_remaining = 0
        self.viewer.active_alert_dialog = object()
        self.viewer.alert_poll_in_progress = False
        self.viewer.alert_refresh_after_ack = False
        self.viewer.update_notification_queue_badge = Mock()
        self.viewer.play_alert_sound = Mock()
        self.viewer.clear_all_notifications = Mock()
        self.viewer.poll_alerts = Mock(side_effect=self.begin_poll)
        self.dialog = self.viewer.show_next_alert.__globals__["AlertDialog"]
        self.dialog.side_effect = lambda *args, **kwargs: Mock()

    def begin_poll(self):
        self.viewer.alert_poll_in_progress = True

    def enqueue(self, title, devices=("pi",)):
        with self.manager.lock:
            self.manager._enqueue_alert({"title": title}, devices)

    def fetch(self, device="pi"):
        response = self.http.get(f"/alerts/{device}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def receive(self, alert):
        self.viewer.handle_alert_result({"ok": True, "alert": alert})

    def test_order_is_shared_across_devices_and_increases_if_clock_moves_back(self):
        with patch("manager_app.state.time_ns", side_effect=[100, 90]):
            self.enqueue("Older", ("pi", "another"))
            self.enqueue("Newer", ("pi", "another"))
        newest = self.fetch()
        self.assertEqual(newest["title"], "Newer")
        self.assertEqual(newest["queue_remaining"], 1)
        self.assertEqual(newest["queue_order"], self.fetch("another")["queue_order"])
        self.assertGreater(newest["queue_order"], self.fetch()["queue_order"])

    def test_newest_is_next_even_if_older_alert_arrived_last(self):
        self.enqueue("Older")
        self.enqueue("Newer")
        self.receive(self.fetch())
        self.receive(self.fetch())
        self.dialog.assert_not_called()  # Don't interrupt the popup on screen.

        self.viewer.finish_current_alert()
        self.viewer.poll_alerts.assert_called_once()
        self.receive(self.fetch())
        self.assertEqual(self.dialog.call_args.args[0], "Newer")

        self.viewer.finish_current_alert()
        self.receive(self.fetch())
        self.assertEqual(self.dialog.call_args.args[0], "Older")

    def test_ok_checks_for_alert_still_on_manager_after_inflight_poll(self):
        self.enqueue("Local")
        self.receive(self.fetch())
        self.enqueue("Already in flight")
        inflight_alert = self.fetch()
        self.viewer.alert_poll_in_progress = True
        self.enqueue("New on Manager")

        self.viewer.finish_current_alert()
        self.viewer.poll_alerts.assert_not_called()
        self.receive(inflight_alert)
        self.viewer.poll_alerts.assert_called_once()
        self.dialog.assert_not_called()
        self.receive(self.fetch())
        self.assertEqual(self.dialog.call_args.args[0], "New on Manager")

    def test_failed_poll_after_ok_shows_local_backlog(self):
        self.enqueue("Local")
        self.receive(self.fetch())
        self.viewer.finish_current_alert()
        self.viewer.handle_alert_result({"ok": False})
        self.assertEqual(self.dialog.call_args.args[0], "Local")

    def test_clearing_drops_inflight_results_and_does_not_open_popup(self):
        self.viewer.alert_refresh_after_ack = True
        self.viewer.clearing_alerts = True
        self.receive({"title": "That should stay cleared", "queue_order": 1})
        self.assertFalse(self.viewer.alert_refresh_after_ack)
        self.assertEqual(self.viewer.pending_alerts, [])
        self.viewer.poll_alerts.assert_not_called()
        self.dialog.assert_not_called()

    def test_older_manager_without_order_field_remains_compatible(self):
        self.receive({"title": "Legacy"})
        self.viewer.finish_current_alert()
        self.receive(None)
        self.assertEqual(self.dialog.call_args.args[0], "Legacy")
