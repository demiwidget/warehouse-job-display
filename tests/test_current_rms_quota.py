import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from manager_app.api_metrics import CurrentRMSApiCounter, CurrentRMSRateLimitError
from manager_app.api_quota import format_current_rms_quota
from manager_app.backend import DashboardMonitorThread
from manager_app.current_rms import CurrentRMSClient, DashboardBuilder
from manager_app.state import ManagerState


class CurrentRMSQuotaTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.counter = CurrentRMSApiCounter(Path(self.directory.name) / "calls.json")

    def test_uses_organisation_headers_not_local_request_count(self):
        self.counter.record()
        self.counter.observe_response(SimpleNamespace(status_code=200, headers={
            "X-Ratelimit-Limit": "1800", "X-Ratelimit-Remaining": "685",
            "X-Ratelimit-Reset": "1797588072",
        }))
        snapshot = self.counter.snapshot()
        self.assertEqual(snapshot["today"], 1)
        self.assertEqual(snapshot["quota"]["used"], 1115)
        self.assertEqual(snapshot["quota"]["reset_at"], 1797588072)
        self.assertIn("1,115/1,800 used (10 min) | 685 left", format_current_rms_quota(snapshot))

    def test_limit_only_does_not_invent_usage(self):
        self.counter.observe_response(SimpleNamespace(status_code=200, headers={"X-RateLimit-Limit": "1800"}))
        snapshot = self.counter.snapshot()
        self.assertIsNone(snapshot["quota"]["used"])
        self.assertIn("usage unavailable", format_current_rms_quota(snapshot))

    def test_429_stops_other_requests_until_retry_after(self):
        response = SimpleNamespace(status_code=429, headers={
            "X-RateLimit-Limit": "1800", "X-RateLimit-Remaining": "0", "Retry-After": "120",
        })
        client = CurrentRMSClient({"current_rms": {"api_key": "test", "subdomain": "test"}})
        with patch("manager_app.current_rms.CURRENT_RMS_API_COUNTER", self.counter), patch(
            "manager_app.current_rms.requests.get", return_value=response
        ) as request:
            with self.assertRaises(CurrentRMSRateLimitError):
                client.get("opportunities")
            with self.assertRaises(CurrentRMSRateLimitError):
                client.get("opportunities")
        request.assert_called_once()
        self.assertGreater(self.counter.snapshot()["quota"]["retry_after_seconds"], 0)

    def test_quota_check_is_small_read_only_request(self):
        state = ManagerState.__new__(ManagerState)
        state.store = Mock()
        state.store.load_settings.return_value = {"current_rms": {"api_key": "test", "subdomain": "test"}}
        state.is_night_sleep_due = Mock(return_value=False)
        with patch("manager_app.state.CurrentRMSClient") as client:
            client.return_value.configured = True
            state.refresh_api_quota()
        client.return_value.get.assert_called_once_with(
            "opportunities", params={"page": 1, "per_page": 1}, timeout=15
        )
        client.return_value.get.return_value.raise_for_status.assert_called_once()

    def test_rate_limit_preserves_last_dashboard_data(self):
        dashboard = DashboardBuilder()
        previous = {"today": {"title": "Today", "out_rows": [{"Job": "Example"}]}}
        dashboard._payloads = previous
        settings = {"current_rms": {"api_key": "test", "subdomain": "test"}}
        with patch.object(dashboard, "_fetch_views", side_effect=CurrentRMSRateLimitError("Rate limited")):
            payloads, alerts = dashboard.refresh_data(settings)
        self.assertIs(payloads, previous)
        self.assertEqual(alerts, [])
        self.assertIn("Rate limited", dashboard._last_error)

    def test_sleep_checks_do_not_trigger_full_refresh_each_minute(self):
        state = Mock()
        state.get_settings.return_value = {"alerts": {"poll_seconds": 300}, "night_sleep": {"enabled": True}}
        state.sync_night_sleep.return_value = False
        monitor = DashboardMonitorThread(state)
        with patch("manager_app.backend.monotonic", return_value=0) as clock:
            self.assertEqual(monitor.tick(), 60)
            for seconds in (60, 120, 180, 240):
                clock.return_value = seconds
                monitor.tick()
            self.assertEqual(state.refresh_dashboard.call_count, 1)
            clock.return_value = 300
            monitor.tick()
            self.assertEqual(state.refresh_dashboard.call_count, 2)

    def test_waking_refreshes_immediately(self):
        state = Mock()
        state.get_settings.return_value = {"alerts": {"poll_seconds": 300}}
        state.sync_night_sleep.side_effect = [True, False]
        monitor = DashboardMonitorThread(state)
        with patch("manager_app.backend.monotonic", return_value=10):
            monitor.tick()
            state.refresh_dashboard.assert_not_called()
            monitor.tick()
            state.refresh_dashboard.assert_called_once()
