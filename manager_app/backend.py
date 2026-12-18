from threading import Event, Thread
import time
from time import monotonic

from manager_app.server import ServerThread
from manager_app.state import ManagerState


class DashboardMonitorThread(Thread):
    def __init__(self, state):
        super().__init__(daemon=True)
        self.state = state
        self.stop_event = Event()
        self.last_refresh = None
        self.was_sleeping = False

    def tick(self):
        settings = self.state.get_settings(include_secret=True)
        interval = max(5, min(3600, int(settings.get("alerts", {}).get("poll_seconds", 300))))
        sleeping = self.state.sync_night_sleep(settings)
        now = monotonic()
        if not sleeping and (self.was_sleeping or self.last_refresh is None or now >= self.last_refresh + interval):
            self.state.refresh_dashboard()
            self.last_refresh = monotonic()
        self.was_sleeping = sleeping
        if sleeping:
            return 60
        return min(60, max(0.1, self.last_refresh + interval - monotonic()))

    def run(self):
        while not self.stop_event.is_set():
            try:
                interval = self.tick()
            except Exception as error:
                self.state.log_exception("Manager", "Background dashboard monitor failed", error)
                interval = 30
            self.stop_event.wait(interval)


class ApiQuotaMonitorThread(Thread):
    def __init__(self, state):
        super().__init__(daemon=True)
        self.state = state
        self.stop_event = Event()

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.state.refresh_api_quota()
            except Exception as error:
                self.state.log_exception("Current RMS", "API quota monitor failed", error)
            self.stop_event.wait(60)


class UpdateMonitorThread(Thread):
    def __init__(self, state):
        super().__init__(daemon=True)
        self.state = state
        self.stop_event = Event()

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.state.refresh_update_status(force=True)
            except Exception as error:
                self.state.log_exception("Updates", "GitHub update monitor failed", error)
            self.stop_event.wait(300)


class DailyQuoteMonitorThread(Thread):
    def __init__(self, state):
        super().__init__(daemon=True)
        self.state = state
        self.stop_event = Event()

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.state.refresh_daily_quote()
            except Exception as error:
                self.state.log_exception("Daily Quote", "Daily quote monitor failed", error)
            self.stop_event.wait(300)


def start_backend(state=None):
    state = state or ManagerState()
    server = ServerThread(state)
    monitor = DashboardMonitorThread(state)
    quota_monitor = ApiQuotaMonitorThread(state)
    update_monitor = UpdateMonitorThread(state)
    daily_quote_monitor = DailyQuoteMonitorThread(state)
    server.start()
    monitor.start()
    quota_monitor.start()
    update_monitor.start()
    daily_quote_monitor.start()
    return state, server, monitor, quota_monitor, update_monitor, daily_quote_monitor


def main():
    state, _server, monitor, quota_monitor, update_monitor, daily_quote_monitor = start_backend()
    state.log_activity("Manager", "Headless Manager Pi backend started.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        state.log_activity("Manager", "Headless Manager Pi backend stopping.", level="warning")
        monitor.stop_event.set()
        quota_monitor.stop_event.set()
        update_monitor.stop_event.set()
        daily_quote_monitor.stop_event.set()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
