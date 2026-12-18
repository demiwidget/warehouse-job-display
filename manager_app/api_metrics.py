from collections import deque
from datetime import date, datetime
import json
import os
from pathlib import Path
from threading import Lock
from time import monotonic, sleep, time

import requests

from manager_app.settings_store import PROJECT_ROOT


COUNTER_PATH = PROJECT_ROOT / "manager_data" / "current_rms_api_calls.json"
QUOTA_WINDOW_SECONDS = 600
DEFAULT_QUOTA_LIMIT = 1800


class CurrentRMSRateLimitError(requests.RequestException):
    """The organisation's Current RMS API quota is temporarily exhausted."""


def header_integer(headers, name):
    try:
        value = int(headers[name.lower()])
        return value if value >= 0 else None
    except (KeyError, TypeError, ValueError):
        return None


class CurrentRMSApiCounter:
    """Small, process-wide counter for requests sent to Current RMS."""

    def __init__(self, path=COUNTER_PATH, rate_limit=DEFAULT_QUOTA_LIMIT,
                 rate_window_seconds=QUOTA_WINDOW_SECONDS):
        self.path = Path(path)
        self.lock = Lock()
        self.rate_limit = max(1, int(rate_limit))
        self.rate_window_seconds = max(1, int(rate_window_seconds))
        self.rate_window = deque()
        self.day = date.today().isoformat()
        self.today = 0
        self.session = 0
        self.recent = deque()
        self.updated_at = ""
        self.quota = {}
        self.blocked_until = 0.0
        self._dirty = False
        self._last_save = 0.0
        self._load()

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            data = {}
        if str(data.get("date") or "") == self.day:
            try:
                self.today = max(0, int(data.get("today", 0)))
            except (TypeError, ValueError):
                self.today = 0

    def _roll_day(self):
        current_day = date.today().isoformat()
        if current_day != self.day:
            self.day = current_day
            self.today = 0
            self.recent.clear()
            self._dirty = True

    def record(self):
        while True:
            slot_time = monotonic()
            with self.lock:
                if self.blocked_until > slot_time:
                    wait = max(1, int(self.blocked_until - slot_time + 0.999))
                    raise CurrentRMSRateLimitError(f"Current RMS rate limited; retry in {wait}s.")
                cutoff = slot_time - self.rate_window_seconds
                while self.rate_window and self.rate_window[0] <= cutoff:
                    self.rate_window.popleft()

                if len(self.rate_window) < self.rate_limit:
                    self.rate_window.append(slot_time)
                    now = time()
                    self._roll_day()
                    self.today += 1
                    self.session += 1
                    self.recent.append(now)
                    self.updated_at = datetime.now().isoformat(timespec="seconds")
                    self._dirty = True
                    self._trim_recent(now)
                    self._save_if_due()
                    return

                wait_seconds = max(
                    0.05,
                    self.rate_window[0] + self.rate_window_seconds - slot_time,
                )
            sleep(wait_seconds)

    def observe_response(self, response):
        headers = {str(key).lower(): value for key, value in response.headers.items()}
        limit = header_integer(headers, "X-RateLimit-Limit")
        remaining = header_integer(headers, "X-RateLimit-Remaining")
        reset = header_integer(headers, "X-RateLimit-Reset")
        retry_after = header_integer(headers, "Retry-After")
        now = time()
        with self.lock:
            if limit is not None:
                if remaining is not None and remaining > limit:
                    remaining = None
                self.quota = {
                    "limit": limit,
                    "remaining": remaining,
                    "reset_at": reset,
                    "checked_at": datetime.now().isoformat(timespec="seconds"),
                    "checked_timestamp": now,
                    "error": "",
                }
            if response.status_code == 429 or remaining == 0:
                delay = retry_after if response.status_code == 429 else None
                if delay is None and reset is not None:
                    delay = max(0, reset - int(now))
                if delay is None:
                    delay = 60
                self.blocked_until = max(self.blocked_until, monotonic() + max(1, delay))

    def mark_quota_error(self, message):
        with self.lock:
            previous = self.quota.get("error", "")
            self.quota["error"] = str(message)
            return previous != str(message)

    def _trim_recent(self, now):
        cutoff = now - 60
        while self.recent and self.recent[0] <= cutoff:
            self.recent.popleft()

    def snapshot(self):
        now = time()
        with self.lock:
            self._roll_day()
            self._trim_recent(now)
            self._save_if_due(force=True)
            quota = dict(self.quota)
            limit = quota.get("limit")
            remaining = quota.get("remaining")
            quota["used"] = limit - remaining if limit is not None and remaining is not None else None
            quota["stale"] = bool(quota.get("error")) or (
                bool(quota.get("checked_timestamp")) and now - quota["checked_timestamp"] > 120
            )
            quota["retry_after_seconds"] = max(0, int(self.blocked_until - monotonic() + 0.999))
            quota["window_seconds"] = QUOTA_WINDOW_SECONDS
            quota.pop("checked_timestamp", None)
            return {
                "date": self.day,
                "today": self.today,
                "session": self.session,
                "last_minute": len(self.recent),
                "rate_limit": self.rate_limit,
                "rate_window_seconds": self.rate_window_seconds,
                "updated_at": self.updated_at,
                "quota": quota,
            }

    def _save_if_due(self, force=False):
        if not self._dirty:
            return
        now = monotonic()
        if not force and now - self._last_save < 30:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(
                json.dumps(
                    {
                        "date": self.day,
                        "today": self.today,
                        "updated_at": self.updated_at,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError:
            return
        self._dirty = False
        self._last_save = now


CURRENT_RMS_API_COUNTER = CurrentRMSApiCounter()
