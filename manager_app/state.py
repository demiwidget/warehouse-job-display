from copy import deepcopy
from datetime import datetime
import hashlib
import hmac
from itertools import zip_longest
import os
import random
import re
import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from threading import Event, Lock, RLock, Thread, Timer
from time import monotonic, sleep, time_ns
import traceback
from uuid import UUID

from app_version import CURRENT_VERSION
from manager_app.activity_log import ActivityLog
from manager_app.current_rms import ALL_DEPARTMENT_TARGET, NO_DEPARTMENT_TARGET, CurrentRMSClient, DashboardBuilder
from manager_app.api_metrics import CURRENT_RMS_API_COUNTER
from manager_app.daily_quote import DailyQuoteService
from manager_app.email_alerts import alert_email_enabled, send_alert_email, send_test_email
from manager_app.security import security_status, set_admin_password
from manager_app.scan_leaderboard import MANUAL_SCAN_ID_PREFIX, MAX_MANUAL_SCAN_QUANTITY, ScanLeaderboardStore
from manager_app.settings_store import PROJECT_ROOT, SettingsStore
from pi_os_update import read_os_update_status

OFFLINE_AFTER_SECONDS = 35
TRANSITIONAL_STATUS_SECONDS = 180
UPDATE_CHECK_CACHE_SECONDS = 300
SCREEN_NAMES = (
    "today",
    "tomorrow",
    "prep",
    "outstanding",
    "unreturned",
    "notifications",
    "quarantines",
    "inspections",
)
MANAGER_UPDATE_STATUS_FILE = "/tmp/warehouse-manager-update-status.json"
MANAGER_UPDATE_LOG_FILE = "/tmp/warehouse-manager-update.log"
STATUS_LABELS = {
    "online": "Online",
    "display_restarting": "Display Restarting",
    "rebooting": "Rebooting",
    "renaming": "Renaming",
    "switching_screen": "Switching Screen",
    "viewer_starting": "Display Starting",
    "updating": "Updating",
    "update_failed": "Update Failed",
    "os_checking": "OS Update Check",
    "os_updating": "OS Updating",
    "os_update_failed": "OS Update Attention",
}
TRANSITIONAL_STATES = {
    "display_restarting",
    "rebooting",
    "renaming",
    "switching_screen",
    "viewer_starting",
    "updating",
    "os_checking",
    "os_updating",
}
UPDATE_ALL_MANAGER_DELAY_SECONDS = 30
MAX_AUDIO_STATUS_AGE_SECONDS = 600
MANAGER_OS_DEVICE_ID = "__manager_pi__"
OS_UPDATE_START_TIMEOUT_SECONDS = 300
OS_UPDATE_RUN_TIMEOUT_SECONDS = 4 * 60 * 60
OS_UPDATE_ACTIVE_STATES = {"checking", "preparing", "updating", "finalising"}
OS_UPDATE_TERMINAL_STATES = {"available", "current", "complete", "attention", "failed"}
WEBHOOK_ITEM_BATCH_IDLE_SECONDS = 2.0
WEBHOOK_ITEM_BATCH_MAX_SECONDS = 30.0


def parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts))
    except Exception:
        return None


def version_parts(value):
    parts = []
    for part in re.split(r"[^0-9]+", str(value or "")):
        if part == "":
            continue
        try:
            parts.append(int(part))
        except Exception:
            parts.append(0)
    return tuple(parts)


def version_is_newer(candidate, current):
    candidate_parts = version_parts(candidate)
    current_parts = version_parts(current)
    if not candidate_parts or not current_parts:
        return False

    for candidate_part, current_part in zip_longest(candidate_parts, current_parts, fillvalue=0):
        if candidate_part > current_part:
            return True
        if candidate_part < current_part:
            return False
    return False


def webhook_payload_identity(payload):
    """Identify an exact Current RMS delivery without dropping later changes."""
    payload_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    action = payload.get("action", {}) if isinstance(payload, dict) else {}
    action_id = str(action.get("id") or "").strip() if isinstance(action, dict) else ""
    if action_id:
        return f"action:{action_id}:payload:{payload_hash}"
    return f"body:{payload_hash}"


def webhook_item_batch_key(payload):
    """Group rapid quantity updates for one job item into one notification."""
    action = payload.get("action", {}) if isinstance(payload, dict) else {}
    if not isinstance(action, dict):
        return ""
    action_type = str(action.get("action_type") or action.get("type") or "").strip().lower()
    if action_type != "update_item":
        return ""
    source = action.get("source") if isinstance(action.get("source"), dict) else {}
    subject = action.get("subject") if isinstance(action.get("subject"), dict) else {}
    opportunity_id = str(action.get("subject_id") or subject.get("id") or "").strip()
    source_id = str(action.get("source_id") or source.get("id") or "").strip()
    if not opportunity_id or not source_id:
        return ""
    return f"opportunity:{opportunity_id}:item:{source_id}"


def parse_time_minutes(value, default="00:00"):
    match = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*$", str(value or default))
    if not match:
        match = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*$", str(default))
    if not match:
        return 0
    hours = max(0, min(23, int(match.group(1))))
    minutes = max(0, min(59, int(match.group(2))))
    return (hours * 60) + minutes


def is_time_in_window(now_minutes, start_minutes, end_minutes):
    if start_minutes == end_minutes:
        return False
    if start_minutes < end_minutes:
        return start_minutes <= now_minutes < end_minutes
    return now_minutes >= start_minutes or now_minutes < end_minutes


class ManagerState:
    def __init__(self, store=None):
        self.store = store or SettingsStore()
        self.activity = ActivityLog()
        self.lock = RLock()
        self.dashboard_lock = RLock()
        self.update_check_lock = Lock()
        self.settings = self.store.load_settings()
        self.devices = self.store.load_devices()
        self.commands = {}
        self.alerts = {device_id: [] for device_id in self.devices}
        self._last_alert_order = 0
        self.webhook_events = {}
        self.webhook_item_batches = {}
        self.webhook_batch_generation = 0
        self.office_gift_last_sent = {}
        self.os_update_batch_lock = Lock()
        self.os_update_batch_cancel = Event()
        self.os_update_batch = {
            "state": "idle",
            "device_ids": [],
            "total": 0,
            "completed": 0,
            "current_device_id": "",
            "current_device_name": "",
            "results": {},
            "message": "No OS update rollout is running.",
            "started_at": "",
            "updated_at": "",
            "finished_at": "",
        }
        self.dashboard = DashboardBuilder()
        self.daily_quote = DailyQuoteService()
        self.scan_leaderboard = ScanLeaderboardStore()
        self.night_sleep_active = None
        self.night_sleep_payload_signature = ""
        self.update_status_checked_at = 0
        self.update_status = {
            "checked_at": "",
            "local_version": CURRENT_VERSION,
            "latest_version": CURRENT_VERSION,
            "manager_update_available": False,
            "message": "Update check has not run yet.",
            "error": "",
            "source": "local",
        }
        self.log_activity("Manager", "Manager app started.")

    def log_activity(self, category, message, level="info", details=None):
        return self.activity.append(category, message, level=level, details=details)

    def log_exception(self, category, message, error=None):
        trace = traceback.format_exc()
        suffix = f": {error}" if error else ""
        return self.log_activity(
            category,
            f"{message}{suffix}",
            level="error",
            details={"traceback": trace},
        )

    def list_activity(self, category="All", level="All", limit=500):
        return self.activity.list_entries(category=category, level=level, limit=limit)

    def clear_activity(self):
        self.activity.clear()
        self.log_activity("Manager", "Activity log cleared.")

    def get_update_status(self):
        with self.lock:
            return dict(self.update_status)

    def _run_git(self, args, timeout=20):
        startupinfo = None
        creationflags = 0
        if sys.platform.startswith("win"):
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        result = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
            startupinfo=startupinfo,
            creationflags=creationflags,
        )
        if result.returncode != 0:
            error_text = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(error_text or f"git {' '.join(args)} failed")
        return (result.stdout or "").strip()

    def _latest_github_version(self):
        if not (PROJECT_ROOT / ".git").exists():
            raise RuntimeError("This manager folder is not a Git clone.")

        upstream = self._run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=10)
        try:
            self._run_git(["fetch", "--quiet"], timeout=30)
        except Exception as error:
            self.log_activity("Updates", f"Could not refresh GitHub update information: {error}", level="warning")

        latest = self._run_git(["show", f"{upstream}:version.txt"], timeout=10).strip()
        if not latest:
            raise RuntimeError("GitHub version.txt was empty.")
        return latest

    def refresh_update_status(self, force=False):
        now_monotonic = monotonic()
        with self.lock:
            cached = dict(self.update_status)
            if not force and now_monotonic - self.update_status_checked_at < UPDATE_CHECK_CACHE_SECONDS:
                return cached

        if not self.update_check_lock.acquire(blocking=False):
            return self.get_update_status()

        try:
            checked_at = datetime.now().isoformat(timespec="seconds")
            status = {
                "checked_at": checked_at,
                "local_version": CURRENT_VERSION,
                "latest_version": CURRENT_VERSION,
                "manager_update_available": False,
                "message": "The manager is on the latest known version.",
                "error": "",
                "source": "local",
            }
            try:
                latest = self._latest_github_version()
                status["latest_version"] = latest
                status["source"] = "github"
                if version_is_newer(latest, CURRENT_VERSION):
                    status["manager_update_available"] = True
                    status["message"] = f"GitHub has version {latest}; this manager is running {CURRENT_VERSION}."
                else:
                    status["message"] = f"GitHub latest version is {latest}."
            except Exception as error:
                status["error"] = str(error)
                status["message"] = f"Could not check GitHub updates: {error}"

            with self.lock:
                previous = dict(self.update_status)
                self.update_status = status
                self.update_status_checked_at = monotonic()

            if status.get("error"):
                self.log_activity("Updates", status["message"], level="warning")
            elif status.get("latest_version") != previous.get("latest_version") or force:
                self.log_activity("Updates", status["message"])
            return dict(status)
        finally:
            self.update_check_lock.release()

    def _manager_pi_ready(self):
        return sys.platform.startswith("linux") and (PROJECT_ROOT / "scripts" / "install_manager_pi.sh").is_file()

    def _service_state(self, service_name):
        systemctl = shutil.which("systemctl")
        if not systemctl or not sys.platform.startswith("linux"):
            return "Unavailable"
        try:
            result = subprocess.run(
                [systemctl, "is-active", service_name],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
                check=False,
            )
            value = (result.stdout or "").strip()
            return value or "unknown"
        except Exception:
            return "unknown"

    def _read_json_file(self, path):
        try:
            import json

            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _read_log_tail(self, path, max_lines=80):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                lines = handle.readlines()
            return "".join(lines[-max_lines:]).strip()
        except Exception:
            return ""

    def get_manager_status(self):
        update_status = self.get_update_status()
        settings = self.store.load_settings()
        night_sleep = self.night_sleep_settings(settings)
        night_sleep["active"] = self.is_night_sleep_due(settings)
        hostname = socket.gethostname().strip() or "Manager Pi"
        manager_ip = ""
        try:
            manager_ip = next(
                (
                    info[4][0]
                    for info in socket.getaddrinfo(hostname, None, socket.AF_INET)
                    if info[4][0] and not info[4][0].startswith("127.")
                ),
                "",
            )
        except OSError:
            pass
        return {
            "version": CURRENT_VERSION,
            "is_manager_pi": self._manager_pi_ready(),
            "hostname": hostname,
            "ip": manager_ip,
            "backend_service": self._service_state("warehouse-manager-backend.service"),
            "display_service": self._service_state("warehouse-manager-display.service"),
            "update_service": self._service_state("warehouse-manager-update.service"),
            "update_status": update_status,
            "manager_update_status": self._read_json_file(MANAGER_UPDATE_STATUS_FILE),
            "manager_update_log": self._read_log_tail(MANAGER_UPDATE_LOG_FILE),
            "os_update_status": read_os_update_status(),
            "night_sleep": night_sleep,
            "security": security_status(),
            "api_calls": CURRENT_RMS_API_COUNTER.snapshot(),
        }

    def change_admin_password(self, current_password, new_password):
        status = set_admin_password(current_password, new_password)
        self.log_activity("Manager", "Manager Pi password changed.")
        return status

    def _sudo_prefix(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return []
        sudo = shutil.which("sudo")
        if not sudo:
            raise RuntimeError("sudo is not available on this manager.")
        return [sudo, "-n"]

    def _run_manager_control(self, action, command, message):
        if not self._manager_pi_ready():
            raise RuntimeError("Manager Pi controls are only available when connected to a Manager Pi backend.")

        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(detail or f"{action} failed with exit code {result.returncode}.")
        self.log_activity("Manager", message, details={"action": action})
        return {"ok": True, "action": action, "message": message}

    def _start_delayed_manager_update(self, delay_seconds=UPDATE_ALL_MANAGER_DELAY_SECONDS):
        def worker():
            if delay_seconds > 0:
                sleep(delay_seconds)
            try:
                self.run_manager_command("update")
            except Exception as error:
                self.log_exception("Manager", "Delayed Manager Pi update failed", error)

        Thread(target=worker, daemon=True).start()

    def run_manager_command(self, action):
        action = str(action or "").strip().lower()
        if action == "check_updates":
            status = self.refresh_update_status(force=True)
            return {"ok": True, "action": action, "message": "Checked GitHub for Manager Pi updates.", "status": status}

        if not self._manager_pi_ready():
            raise RuntimeError("Manager Pi controls are only available when connected to a Manager Pi backend.")

        if action == "update_all":
            with self.lock:
                device_ids = sorted(str(device_id) for device_id in self.devices.keys() if str(device_id).strip())
            if device_ids:
                self.queue_command(device_ids, "update")
            delay_seconds = UPDATE_ALL_MANAGER_DELAY_SECONDS if device_ids else 0
            self._start_delayed_manager_update(delay_seconds)
            message = (
                f"Queued GitHub update for {len(device_ids)} dashboard Pi screen(s). "
                f"Manager Pi update will start {'now' if delay_seconds == 0 else f'in {delay_seconds} seconds'}."
            )
            self.log_activity(
                "Updates",
                message,
                details={"device_ids": device_ids, "manager_delay_seconds": delay_seconds},
            )
            return {
                "ok": True,
                "action": action,
                "message": message,
                "device_count": len(device_ids),
                "manager_delay_seconds": delay_seconds,
            }

        systemctl = "/usr/bin/systemctl" if os.path.exists("/usr/bin/systemctl") else (shutil.which("systemctl") or "/usr/bin/systemctl")
        reboot = "/usr/sbin/reboot" if os.path.exists("/usr/sbin/reboot") else (shutil.which("reboot") or "/usr/sbin/reboot")
        sudo = self._sudo_prefix()

        commands = {
            "update": (
                sudo + [systemctl, "--no-block", "start", "warehouse-manager-update.service"],
                "Started Manager Pi update from GitHub.",
            ),
            "restart_backend": (
                sudo + [systemctl, "--no-block", "restart", "warehouse-manager-backend.service"],
                "Restarting Manager Pi backend service.",
            ),
            "restart_display": (
                sudo + [systemctl, "--no-block", "restart", "warehouse-manager-display.service"],
                "Restarting Manager Pi status display.",
            ),
            "reboot": (
                sudo + [reboot],
                "Rebooting Manager Pi.",
            ),
            "os_update_check": (
                sudo + [systemctl, "--no-block", "start", "warehouse-manager-os-update-check.service"],
                "Started Manager Pi OS update check.",
            ),
            "os_update_install": (
                sudo + [systemctl, "--no-block", "start", "warehouse-manager-os-update.service"],
                "Started Manager Pi OS update. The Manager Pi will restart after package changes.",
            ),
        }
        if action not in commands:
            raise RuntimeError(f"Unsupported Manager Pi action: {action}")

        command, message = commands[action]
        return self._run_manager_control(action, command, message)

    def get_settings(self, include_secret=False):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
            if include_secret:
                return settings

            sanitized = {
                "server": dict(settings.get("server", {})),
                "current_rms": dict(settings.get("current_rms", {})),
                "daily_quote": dict(settings.get("daily_quote", {})),
                "scan_leaderboard": dict(settings.get("scan_leaderboard", {})),
            }
            api_key = sanitized["current_rms"].get("api_key", "")
            sanitized["current_rms"]["api_key"] = "*" * min(len(api_key), 10) if api_key else ""
            quote_api_key = sanitized["daily_quote"].get("api_key", "")
            sanitized["daily_quote"]["api_key"] = (
                "*" * min(len(quote_api_key), 10) if quote_api_key else ""
            )
            signing_secret = sanitized["scan_leaderboard"].get("signing_secret", "")
            sanitized["scan_leaderboard"]["signing_secret"] = (
                "*" * min(len(signing_secret), 10) if signing_secret else ""
            )
            return sanitized

    def save_settings(self, updates):
        with self.lock:
            merged = self.store.load_settings()
            for section, values in (updates or {}).items():
                if isinstance(values, dict) and isinstance(merged.get(section), dict):
                    merged[section].update(values)
                else:
                    merged[section] = values
            self.settings = self.store.save_settings(merged)
        with self.dashboard_lock:
            self.dashboard.refresh()
        sections = ", ".join(sorted(str(key) for key in (updates or {}).keys())) or "settings"
        self.log_activity("Settings", f"Saved {sections} settings.")
        return self.settings

    def night_sleep_settings(self, settings=None):
        settings = settings or self.store.load_settings()
        sleep_settings = settings.get("night_sleep", {}) or {}
        return {
            "enabled": bool(sleep_settings.get("enabled", False)),
            "start": str(sleep_settings.get("start") or "19:00").strip() or "19:00",
            "end": str(sleep_settings.get("end") or "06:00").strip() or "06:00",
            "text": str(sleep_settings.get("text") or "Manager is sleeping\nBoards will wake in the morning"),
            "background": str(sleep_settings.get("background") or "#02060a"),
            "foreground": str(sleep_settings.get("foreground") or "#b7f7d4"),
        }

    def is_night_sleep_due(self, settings=None, now=None):
        sleep_settings = self.night_sleep_settings(settings)
        if not sleep_settings["enabled"]:
            return False
        now = now or datetime.now()
        start = parse_time_minutes(sleep_settings["start"], "19:00")
        end = parse_time_minutes(sleep_settings["end"], "06:00")
        now_minutes = (now.hour * 60) + now.minute
        return is_time_in_window(now_minutes, start, end)

    def night_sleep_payload(self, settings=None):
        sleep_settings = self.night_sleep_settings(settings)
        return {
            "mode": "night_sleep",
            "text": sleep_settings["text"],
            "background": sleep_settings["background"],
            "foreground": sleep_settings["foreground"],
            "clear_notifications": True,
        }

    def sync_night_sleep(self, settings=None, force_device_ids=None):
        settings = settings or self.store.load_settings()
        active = self.is_night_sleep_due(settings)
        payload = self.night_sleep_payload(settings)
        payload_signature = repr(sorted(payload.items()))
        force_ids = [str(device_id) for device_id in (force_device_ids or []) if str(device_id).strip()]

        with self.lock:
            previous = self.night_sleep_active
            previous_payload_signature = self.night_sleep_payload_signature
            self.night_sleep_active = active
            self.night_sleep_payload_signature = payload_signature if active else ""
            device_ids = force_ids or list(self.devices.keys())
            should_queue = bool(device_ids) and (
                bool(force_ids)
                or (previous is None and active)
                or (previous is not None and previous != active)
                or (active and previous_payload_signature != payload_signature)
            )

        if not should_queue:
            return active

        if active:
            with self.lock:
                for queue in self.alerts.values():
                    queue.clear()
            self.queue_command(device_ids, "maintenance_show", **payload)
            self.log_activity(
                "Sleep",
                f"Night sleep active; showing sleeping screen on {len(device_ids)} Pi screen(s).",
            )
        else:
            self.queue_command(device_ids, "maintenance_hide")
            if previous:
                self.log_activity(
                    "Sleep",
                    f"Night sleep ended; waking {len(device_ids)} Pi screen(s).",
                )
        return active

    def test_current_rms(self, api_settings=None):
        with self.lock:
            settings = self.store.load_settings()
            if api_settings:
                settings.setdefault("current_rms", {}).update(api_settings)
        self.log_activity("Current RMS", "Testing Current RMS connection.")
        success, message = self.dashboard.test_connection(settings)
        self.log_activity(
            "Current RMS",
            message,
            level="info" if success else "error",
        )
        return success, message

    def refresh_api_quota(self):
        settings = self.store.load_settings()
        if self.is_night_sleep_due(settings):
            return
        client = CurrentRMSClient(settings)
        if not client.configured:
            return
        try:
            response = client.get("opportunities", params={"page": 1, "per_page": 1}, timeout=15)
            response.raise_for_status()
        except Exception as error:
            if CURRENT_RMS_API_COUNTER.mark_quota_error(error):
                self.log_activity("Current RMS", f"API quota check unavailable: {error}", level="warning")

    def test_email_alerts(self, alerts_settings=None):
        with self.lock:
            settings = self.store.load_settings()
            if alerts_settings:
                settings.setdefault("alerts", {}).update(alerts_settings)
        self.log_activity("Email", "Sending SMTP test email.")
        success, message = send_test_email(settings)
        self.log_activity("Email", message, level="info" if success else "error")
        return success, message

    def _remove_legacy_device(self, legacy_id, device_id):
        if legacy_id and legacy_id != device_id:
            removed_device = self.devices.pop(legacy_id, None)
            removed_alerts = self.alerts.pop(legacy_id, None)
            removed_command = self.commands.pop(legacy_id, None)
            if removed_device is not None or removed_alerts is not None or removed_command is not None:
                self.log_activity(
                    "Pis",
                    f"Removed legacy device row {legacy_id} after {device_id} re-registered.",
                )

    def _merge_device_identity(self, existing, payload, remote_addr, now):
        existing.update(
            {
                "id": payload.get("id") or existing.get("id") or "",
                "name": payload.get("name") or existing.get("name") or payload.get("id") or "",
                "screen": payload.get("screen") or existing.get("screen") or "today",
                "version": payload.get("version") or existing.get("version") or "",
                "display_scale": payload.get("display_scale") or existing.get("display_scale") or 100,
                "compact_layout": payload.get("compact_layout") or existing.get("compact_layout") or "auto",
                "ip": remote_addr or existing.get("ip") or "",
                "last_seen": now,
            }
        )
        audio_status = payload.get("audio_status")
        if isinstance(audio_status, dict):
            existing["audio_status"] = audio_status
            existing["audio_checked_at"] = now
        os_update_status = payload.get("os_update_status")
        if isinstance(os_update_status, dict):
            existing["os_update_status"] = os_update_status
            existing["os_update_checked_at"] = now

    def _apply_status_update(self, existing, payload, now):
        state = str(payload.get("state", "")).strip()
        if not state:
            return
        message = str(payload.get("message", "")).strip() or STATUS_LABELS.get(state, state.replace("_", " ").title())
        source = str(payload.get("source", "")).strip() or "agent"
        existing["status_state"] = state
        existing["status_message"] = message
        existing["status_source"] = source
        existing["status_updated_at"] = now

    def register_device(self, payload, remote_addr):
        device_id = str(payload.get("id", "")).strip()
        if not device_id:
            return None
        legacy_id = str(payload.get("legacy_id", "")).strip()

        now = datetime.now().isoformat(timespec="seconds")
        with self.lock:
            self._remove_legacy_device(legacy_id, device_id)
            existing = self.devices.get(device_id, {})
            before = dict(existing)
            self._merge_device_identity(existing, payload, remote_addr, now)
            self._apply_status_update(existing, payload, now)
            self.devices[device_id] = existing
            self.alerts.setdefault(device_id, [])
            self.store.save_devices(self.devices)
            result = dict(existing)

        if not before:
            self.log_activity(
                "Pis",
                f"{result.get('name') or device_id} registered from {result.get('ip') or 'unknown IP'}.",
                details={"device_id": device_id, "version": result.get("version"), "screen": result.get("screen")},
            )
        elif any(before.get(key) != result.get(key) for key in ("name", "ip", "version")):
            self.log_activity(
                "Pis",
                f"{result.get('name') or device_id} updated registration details.",
                details={
                    "device_id": device_id,
                    "ip": result.get("ip"),
                    "version": result.get("version"),
                },
            )
        try:
            settings = self.store.load_settings()
            if self.is_night_sleep_due(settings):
                self.sync_night_sleep(settings, force_device_ids=[device_id])
        except Exception as error:
            self.log_exception("Sleep", f"Could not sync night sleep for {device_id}", error)
        return result

    def report_device_status(self, payload, remote_addr):
        device_id = str(payload.get("id", "")).strip()
        if not device_id:
            return None
        legacy_id = str(payload.get("legacy_id", "")).strip()
        event_only = bool(payload.get("event_only"))
        source = str(payload.get("source", "")).strip() or "agent"
        message = str(payload.get("message", "")).strip()

        now = datetime.now().isoformat(timespec="seconds")
        with self.lock:
            self._remove_legacy_device(legacy_id, device_id)
            existing = self.devices.get(device_id, {})
            previous_state = str(existing.get("status_state", "")).strip()
            previous_message = str(existing.get("status_message", "")).strip()
            self._merge_device_identity(existing, payload, remote_addr, now)
            if not event_only:
                self._apply_status_update(existing, payload, now)
            self.devices[device_id] = existing
            self.alerts.setdefault(device_id, [])
            self.store.save_devices(self.devices)
            result = dict(existing)

        if event_only:
            category = "Audio" if source == "audio" else "OS Updates" if source == "os_update" else "Pis"
            level = str(payload.get("level", "")).strip().lower() or "info"
            if level not in {"info", "warning", "error"}:
                level = "info"
            self.log_activity(
                category,
                f"{result.get('name') or device_id}: {message or 'Event received.'}",
                level=level,
                details={
                    "device_id": device_id,
                    "source": source,
                    "audio_status": payload.get("audio_status"),
                    "os_update_status": payload.get("os_update_status"),
                },
            )
            return result

        state = str(result.get("status_state", "")).strip()
        message = str(result.get("status_message", "")).strip()
        if state and (state != previous_state or message != previous_message):
            category = "OS Updates" if source == "os_update" else "Updates" if state == "updating" else "Pis"
            self.log_activity(
                category,
                f"{result.get('name') or device_id}: {STATUS_LABELS.get(state, state.replace('_', ' ').title())}.",
                details={"device_id": device_id, "message": message, "source": result.get("status_source")},
            )
        return result

    def list_devices(self):
        state_events = []
        should_save = False
        with self.lock:
            now = datetime.now()
            update_status = dict(self.update_status)
            latest_version = str(update_status.get("latest_version") or CURRENT_VERSION).strip()
            devices = []
            for raw in self.devices.values():
                item = dict(raw)
                last_seen_dt = parse_iso(item.get("last_seen"))
                status_updated_dt = parse_iso(item.get("status_updated_at")) or last_seen_dt
                status_state = str(item.get("status_state", "")).strip() or "online"
                status_message = str(item.get("status_message", "")).strip()
                stale_seconds = None
                status_age_seconds = None
                if last_seen_dt:
                    stale_seconds = max(0, int((now - last_seen_dt).total_seconds()))
                if status_updated_dt:
                    status_age_seconds = max(0, int((now - status_updated_dt).total_seconds()))

                transition_is_current = (
                    status_state in TRANSITIONAL_STATES
                    and status_age_seconds is not None
                    and status_age_seconds <= TRANSITIONAL_STATUS_SECONDS
                )
                if status_state in TRANSITIONAL_STATES and not transition_is_current:
                    status_state = "online"
                    status_message = "Heartbeat active."

                if stale_seconds is None:
                    display_state = "Unknown"
                elif stale_seconds <= OFFLINE_AFTER_SECONDS:
                    display_state = STATUS_LABELS.get(status_state, status_state.replace("_", " ").title())
                elif transition_is_current:
                    display_state = STATUS_LABELS.get(status_state, status_state.replace("_", " ").title())
                else:
                    display_state = "Offline"

                if display_state == "Offline":
                    status_message = f"No heartbeat for {stale_seconds}s." if stale_seconds is not None else "No heartbeat received."
                elif not status_message:
                    status_message = "Heartbeat active."

                audio_status = item.get("audio_status", {}) if isinstance(item.get("audio_status", {}), dict) else {}
                audio_checked_dt = parse_iso(item.get("audio_checked_at"))
                audio_age_seconds = None
                if audio_checked_dt:
                    audio_age_seconds = max(0, int((now - audio_checked_dt).total_seconds()))
                if not audio_status:
                    item["audio"] = "Not checked"
                    item["audio_detail"] = "No sound check has been reported yet."
                elif audio_age_seconds is not None and audio_age_seconds > MAX_AUDIO_STATUS_AGE_SECONDS:
                    item["audio"] = "Check stale"
                    item["audio_detail"] = str(audio_status.get("summary") or "Last audio check is stale.")
                elif audio_status.get("ok"):
                    item["audio"] = "Audio OK"
                    item["audio_detail"] = str(audio_status.get("detail") or audio_status.get("summary") or "Audio OK.")
                else:
                    item["audio"] = "Audio Issue"
                    item["audio_detail"] = str(audio_status.get("summary") or audio_status.get("detail") or "Audio check failed.")
                item["audio_checked_at"] = item.get("audio_checked_at", "")

                if status_updated_dt:
                    status_message = f"{status_message} ({status_updated_dt.strftime('%d/%m/%Y %H:%M:%S')})"

                item["state"] = display_state
                item["activity"] = status_message
                device_version = str(item.get("version", "")).strip()
                if device_version and latest_version and version_is_newer(latest_version, device_version):
                    item["update"] = f"Available {latest_version}"
                elif device_version:
                    item["update"] = "Current"
                else:
                    item["update"] = "Unknown"
                previous_display_state = str(raw.get("last_display_state", "")).strip()
                if display_state and display_state != previous_display_state:
                    raw["last_display_state"] = display_state
                    should_save = True
                    state_events.append(
                        {
                            "category": "Updates" if display_state == "Updating" else "Pis",
                            "message": f"{item.get('name') or item.get('id')}: {display_state}.",
                            "details": {"device_id": item.get("id"), "activity": status_message},
                        }
                    )
                devices.append(item)

            if should_save:
                self.store.save_devices(self.devices)

        for event in state_events:
            self.log_activity(event["category"], event["message"], details=event["details"])

        return sorted(
            devices,
            key=lambda item: (item.get("name", item.get("id", "")), item.get("id", "")),
        )

    def list_sound_files(self):
        sounds_dir = PROJECT_ROOT / "sounds"
        sounds_dir.mkdir(parents=True, exist_ok=True)
        return [
            {
                "name": path.name,
                "size": path.stat().st_size,
                "office_gift": path.name.lower().startswith("office-gift-"),
            }
            for path in sorted(sounds_dir.glob("*.wav"), key=lambda item: item.name.lower())
            if path.is_file()
        ]

    def upload_sound(self, source_path):
        source = Path(source_path)
        if source.suffix.lower() != ".wav" or source.name != str(source.name):
            raise ValueError("Upload a .wav sound file.")
        target_dir = PROJECT_ROOT / "sounds"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / source.name
        if source.resolve() != target.resolve():
            shutil.copy2(source, target)
        self.log_activity("Settings", f"Uploaded alert sound {target.name}.")
        return target.name

    def _office_gift_sound_files(self, gift):
        configured = [str(value or "").strip() for value in (gift.get("sound_files") or [])]
        if not configured:
            configured = [item["name"] for item in self.list_sound_files() if item.get("office_gift")]
        return [
            sound_name
            for sound_name in configured
            if sound_name
            and Path(sound_name).name == sound_name
            and Path(sound_name).suffix.lower() == ".wav"
            and (PROJECT_ROOT / "sounds" / sound_name).is_file()
        ]

    def office_gift_config(self, sender_device_id):
        sender_device_id = str(sender_device_id or "").strip()
        with self.lock:
            settings = self.store.load_settings()
            gift = settings.get("office_gift", {}) or {}
            senders = {
                str(device_id).strip()
                for device_id in (gift.get("sender_device_ids") or [])
                if str(device_id).strip()
            }
            recipients = [
                str(device_id).strip()
                for device_id in (gift.get("recipient_device_ids") or [])
                if str(device_id).strip() and str(device_id).strip() in self.devices
            ]
            registered = sender_device_id in self.devices
            sounds_ready = bool(self._office_gift_sound_files(gift))
        enabled = bool(gift.get("enabled", True))
        return {
            "enabled": enabled,
            "visible": bool(enabled and registered and ("*" in senders or sender_device_id in senders)),
            "button_text": str(gift.get("button_text") or "Send a gift to the office"),
            "recipient_count": len(recipients),
            "ready": bool(recipients and sounds_ready),
            "cooldown_seconds": int(gift.get("cooldown_seconds", 10) or 10),
        }

    def scan_leaderboard_payload(self, device_id):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
            config = deepcopy(settings.get("scan_leaderboard", {}) or {})
        return self.scan_leaderboard.payload(config, device_id=device_id)

    def accept_zebra_scan(
        self,
        payload,
        raw_body=b"",
        signature="",
        header_event_id="",
        header_event_type="",
    ):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
            config = settings.get("scan_leaderboard", {}) or {}

        if not config.get("enabled", False):
            raise PermissionError("The scanned leaderboard webhook is not enabled.")
        if not isinstance(payload, dict):
            raise ValueError("A JSON scan event is required.")

        signing_secret = str(config.get("signing_secret") or "").strip()
        if signing_secret:
            expected = "sha256=" + hmac.new(
                signing_secret.encode("utf-8"),
                bytes(raw_body or b""),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(str(signature or "").strip().lower(), expected):
                raise PermissionError("The Zebra webhook signature is invalid.")

        event_id = str(payload.get("eventId") or "").strip()
        if not event_id:
            raise ValueError("eventId is required.")
        if len(event_id) > 200:
            raise ValueError("eventId is too long.")
        if event_id.startswith(MANUAL_SCAN_ID_PREFIX):
            raise ValueError("This event ID is reserved for manual scan additions.")
        header_event_id = str(header_event_id or "").strip()
        if header_event_id and not hmac.compare_digest(header_event_id, event_id):
            raise ValueError("X-Zebra-Event-Id does not match the JSON eventId.")

        event_type = str(payload.get("eventType") or "").strip()
        if event_type not in {"scan.completed", "scan.test"}:
            raise ValueError("eventType must be scan.completed or scan.test.")
        header_event_type = str(header_event_type or "").strip()
        if header_event_type and not hmac.compare_digest(header_event_type, event_type):
            raise ValueError("X-Zebra-Event-Type does not match the JSON eventType.")
        raw_accepted_quantity = payload.get("acceptedQuantity", 0) or 0
        try:
            accepted_quantity = int(raw_accepted_quantity)
        except (TypeError, ValueError):
            raise ValueError("acceptedQuantity must be a whole number.") from None
        if isinstance(raw_accepted_quantity, float) and not raw_accepted_quantity.is_integer():
            raise ValueError("acceptedQuantity must be a whole number.")
        if accepted_quantity < 0 or accepted_quantity > 1000:
            raise ValueError("acceptedQuantity must be between 0 and 1000.")

        occurred_at = str(payload.get("occurredAt") or "").strip()
        if occurred_at:
            parsed = parse_iso(occurred_at.replace("Z", "+00:00"))
            if parsed is None:
                raise ValueError("occurredAt must be an ISO-8601 date and time.")

        clean_payload = {
            "eventId": event_id,
            "eventType": event_type,
            "occurredAt": occurred_at,
            "operator": str(payload.get("operator") or "Unknown operator").strip()[:160]
            or "Unknown operator",
            "workstation": str(payload.get("workstation") or "").strip()[:160],
            "result": str(payload.get("result") or "").strip()[:64],
            "acceptedQuantity": accepted_quantity,
            "scannerId": str(payload.get("scannerId") or "").strip()[:80],
            "source": str(payload.get("source") or "").strip()[:120],
        }
        result = self.scan_leaderboard.record(clean_payload)
        if not result.get("duplicate"):
            if event_type == "scan.test":
                self.log_activity("Scans", "Zebra webhook test received successfully.")
            elif clean_payload["source"] == "manager-test":
                self.log_activity(
                    "Scans",
                    (
                        f"Added a test scan for {clean_payload['operator']}."
                    ),
                    details={
                        "event_id": event_id,
                        "workstation": clean_payload["workstation"],
                        "day": result.get("day"),
                    },
                )
        return result

    def scan_leaderboard_operators(self):
        return self.scan_leaderboard.operator_names()

    def add_scan_leaderboard_manual(self, operator, quantity, request_id):
        if not isinstance(operator, str) or not 1 <= len(operator.strip()) <= 160:
            raise ValueError("Enter an operator name between 1 and 160 characters.")
        if type(quantity) is not int or not 1 <= quantity <= MAX_MANUAL_SCAN_QUANTITY:
            raise ValueError(f"Enter a whole number of scans from 1 to {MAX_MANUAL_SCAN_QUANTITY}.")
        if not isinstance(request_id, str):
            raise ValueError("A valid manual scan request ID is required.")
        try:
            event_id = MANUAL_SCAN_ID_PREFIX + UUID(request_id).hex
        except ValueError:
            raise ValueError("A valid manual scan request ID is required.") from None

        with self.lock:
            config = self.store.load_settings().get("scan_leaderboard", {}) or {}
        if not config.get("enabled", False):
            raise ValueError("Enable the scanned leaderboard before adding scans.")

        operator = operator.strip()
        known_names = self.scan_leaderboard_operators()
        if operator not in known_names:
            matches = [name for name in known_names if name.casefold() == operator.casefold()]
            if len(matches) > 1:
                raise ValueError("Select the operator's exact name from the list.")
            if matches:
                operator = matches[0]

        result = self.scan_leaderboard.record({
            "eventId": event_id,
            "eventType": "scan.completed",
            "operator": operator,
            "acceptedQuantity": quantity,
        })
        if not result["duplicate"]:
            self.log_activity(
                "Scans",
                f"Manually added {quantity} scan(s) for {operator}.",
                details={
                    "event_id": event_id,
                    "operator": operator,
                    "quantity": quantity,
                    "day": result["day"],
                },
            )
        return {**result, "operator": operator}

    def add_scan_leaderboard_test(self, operator="Manager test"):
        with self.lock:
            settings = self.store.load_settings()
            config = settings.get("scan_leaderboard", {}) or {}
        if not config.get("enabled", False):
            raise RuntimeError("Enable the scanned leaderboard before adding a test scan.")

        payload = {
            "eventId": f"manager-test-{os.urandom(16).hex()}",
            "eventType": "scan.completed",
            "occurredAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "operator": str(operator or "Manager test").strip()[:160] or "Manager test",
            "workstation": "Warehouse Manager",
            "result": "success",
            "acceptedQuantity": 1,
            "scannerId": "manager-test",
            "source": "manager-test",
        }
        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        signing_secret = str(config.get("signing_secret") or "").strip()
        signature = ""
        if signing_secret:
            signature = "sha256=" + hmac.new(
                signing_secret.encode("utf-8"),
                raw_body,
                hashlib.sha256,
            ).hexdigest()
        return self.accept_zebra_scan(
            payload,
            raw_body=raw_body,
            signature=signature,
            header_event_id=payload["eventId"],
            header_event_type=payload["eventType"],
        )

    def reset_scan_leaderboard_today(self):
        result = self.scan_leaderboard.reset_today()
        self.log_activity(
            "Scans",
            f"Cleared today's scanned leaderboard ({result['previous_total']} scan(s)).",
        )
        return result

    def send_office_gift(self, sender_device_id, remote_addr=""):
        sender_device_id = str(sender_device_id or "").strip()
        remote_addr = str(remote_addr or "").removeprefix("::ffff:").strip()
        with self.lock:
            settings = self.store.load_settings()
            gift = settings.get("office_gift", {}) or {}
            sender = self.devices.get(sender_device_id)
            if not sender:
                raise PermissionError("This dashboard is not registered with the Manager Pi.")

            registered_ip = str(sender.get("ip") or "").removeprefix("::ffff:").strip()
            if remote_addr not in {"127.0.0.1", "::1"} and registered_ip and remote_addr != registered_ip:
                raise PermissionError("The sender identity did not match this dashboard.")
            if not gift.get("enabled", True):
                raise PermissionError("Office gifts are currently disabled.")

            allowed_senders = {
                str(device_id).strip()
                for device_id in (gift.get("sender_device_ids") or [])
                if str(device_id).strip()
            }
            if "*" not in allowed_senders and sender_device_id not in allowed_senders:
                raise PermissionError("This dashboard is not allowed to send office gifts.")

            recipient_ids = list(
                dict.fromkeys(
                    str(device_id).strip()
                    for device_id in (gift.get("recipient_device_ids") or [])
                    if str(device_id).strip() and str(device_id).strip() in self.devices
                )
            )
            if not recipient_ids:
                raise ValueError("No office recipient dashboards have been configured.")

            sound_files = self._office_gift_sound_files(gift)
            if not sound_files:
                raise ValueError("No office gift sound files are available on the Manager Pi.")

            cooldown_seconds = max(3, min(300, int(gift.get("cooldown_seconds", 10) or 10)))
            now = monotonic()
            last_sent = float(self.office_gift_last_sent.get(sender_device_id, 0) or 0)
            remaining = max(0, int(round(cooldown_seconds - (now - last_sent))))
            if remaining > 0:
                raise RuntimeError(f"Please wait {remaining} second(s) before sending another gift.")

            sound_name = random.choice(sound_files)
            alert = {
                "type": "office_gift",
                "title": "Office gift",
                "html": "",
                "show_popup": False,
                "play_sound": True,
                "sound": sound_name,
            }
            self._enqueue_alert(alert, recipient_ids)
            self.office_gift_last_sent[sender_device_id] = now
            sender_name = str(sender.get("name") or sender_device_id)

        self.log_activity(
            "Office Gift",
            f"{sender_name} sent a gift to {len(recipient_ids)} office screen(s).",
            details={
                "sender_device_id": sender_device_id,
                "recipient_device_ids": recipient_ids,
                "sound": sound_name,
            },
        )
        return {
            "success": True,
            "message": "Gift sent to the office!",
            "recipient_count": len(recipient_ids),
            "cooldown_seconds": cooldown_seconds,
        }

    def queue_command(self, device_ids, action, **extra):
        command = {"action": action}
        command.update({key: value for key, value in extra.items() if value not in (None, "")})

        with self.lock:
            for device_id in device_ids:
                self.commands[str(device_id)] = dict(command)
        self.log_activity(
            "Commands",
            f"Queued {action} for {len(device_ids)} Pi screen(s).",
            details={"device_ids": [str(device_id) for device_id in device_ids], "command": command},
        )
        return command

    def remove_devices(self, device_ids):
        clean_ids = [str(device_id).strip() for device_id in (device_ids or []) if str(device_id).strip()]
        if not clean_ids:
            return 0

        removed = []
        with self.lock:
            for device_id in clean_ids:
                device = self.devices.pop(device_id, None)
                self.commands.pop(device_id, None)
                self.alerts.pop(device_id, None)
                if device is not None:
                    removed.append(device_id)

            if removed:
                self.store.save_devices(self.devices)

        if removed:
            self.log_activity(
                "Pis",
                f"Removed {len(removed)} Pi screen(s) from the manager list.",
                details={"device_ids": removed},
            )
        return len(removed)

    def poll_command(self, device_id):
        with self.lock:
            command = self.commands.pop(str(device_id), None)
        if command:
            self.log_activity(
                "Commands",
                f"Pi {device_id} collected command {command.get('action')}.",
                details={"device_id": str(device_id), "command": command},
            )
        return command

    def get_os_update_batch_status(self):
        with self.os_update_batch_lock:
            return deepcopy(self.os_update_batch)

    def _set_os_update_batch(self, **updates):
        with self.os_update_batch_lock:
            self.os_update_batch.update(updates)
            self.os_update_batch["updated_at"] = datetime.now().isoformat(timespec="seconds")
            return deepcopy(self.os_update_batch)

    def _validate_screen_os_update_targets(self, device_ids):
        clean_ids = list(
            dict.fromkeys(
                str(device_id).strip()
                for device_id in (device_ids or [])
                if str(device_id).strip() and str(device_id).strip() != MANAGER_OS_DEVICE_ID
            )
        )
        if not clean_ids:
            raise ValueError("Select at least one dashboard Pi to update.")

        now = datetime.now()
        unsupported = []
        offline = []
        busy = []
        names = {}
        with self.lock:
            for device_id in clean_ids:
                device = self.devices.get(device_id)
                if not device:
                    unsupported.append(device_id)
                    continue
                names[device_id] = str(device.get("name") or device_id)
                status = device.get("os_update_status", {})
                if not isinstance(status, dict) or not status.get("supported"):
                    unsupported.append(names[device_id])
                elif str(status.get("state") or "").strip().lower() in OS_UPDATE_ACTIVE_STATES:
                    busy.append(names[device_id])
                last_seen = parse_iso(device.get("last_seen"))
                if not last_seen or (now - last_seen).total_seconds() > OFFLINE_AFTER_SECONDS:
                    offline.append(names[device_id])

        if unsupported:
            raise ValueError(
                "Update the dashboard app from GitHub first on: " + ", ".join(unsupported)
            )
        if offline:
            raise ValueError("These dashboard Pis are offline: " + ", ".join(offline))
        if busy:
            raise ValueError("Wait for the current OS check or update to finish on: " + ", ".join(busy))
        return clean_ids, names

    def start_os_updates_at_once(self, device_ids, include_manager=False):
        requested_ids = [
            str(device_id).strip()
            for device_id in (device_ids or [])
            if str(device_id).strip() and str(device_id).strip() != MANAGER_OS_DEVICE_ID
        ]
        clean_ids = []
        names = {}
        if requested_ids:
            clean_ids, names = self._validate_screen_os_update_targets(requested_ids)
        if not clean_ids and not include_manager:
            raise ValueError("Select at least one Raspberry Pi to update.")

        with self.os_update_batch_lock:
            if self.os_update_batch.get("state") == "running":
                raise RuntimeError("Wait for the current sequential OS update rollout to finish.")

        if include_manager:
            manager_status = self.get_manager_status()
            if not manager_status.get("is_manager_pi"):
                raise RuntimeError("Manager Pi OS controls are unavailable until its app is updated.")
            os_status = manager_status.get("os_update_status", {})
            if not isinstance(os_status, dict) or not os_status.get("supported"):
                raise RuntimeError("Manager Pi OS controls are not installed yet. Update the Manager Pi app first.")
            if str(os_status.get("state") or "").strip().lower() in OS_UPDATE_ACTIVE_STATES:
                raise RuntimeError("Wait for the current Manager Pi OS operation to finish.")

        if clean_ids:
            self.queue_command(clean_ids, "os_update_install")
        if include_manager:
            self.run_manager_command("os_update_install")

        total = len(clean_ids) + (1 if include_manager else 0)
        message = f"Started Raspberry Pi OS updates on {total} Pi(s) at the same time."
        if include_manager:
            message += " The Manager Pi may go offline briefly while it restarts."
        self.log_activity(
            "OS Updates",
            message,
            details={
                "device_ids": clean_ids,
                "device_names": names,
                "include_manager": bool(include_manager),
            },
        )
        return {
            "ok": True,
            "message": message,
            "device_count": total,
            "device_ids": clean_ids,
            "include_manager": bool(include_manager),
        }

    def start_os_update_batch(self, device_ids):
        clean_ids, names = self._validate_screen_os_update_targets(device_ids)

        started_at = datetime.now().isoformat(timespec="seconds")
        with self.os_update_batch_lock:
            if self.os_update_batch.get("state") == "running":
                raise RuntimeError("An OS update rollout is already running.")
            self.os_update_batch_cancel.clear()
            self.os_update_batch.update(
                {
                    "state": "running",
                    "device_ids": clean_ids,
                    "total": len(clean_ids),
                    "completed": 0,
                    "current_device_id": "",
                    "current_device_name": "",
                    "results": {},
                    "message": f"Preparing a sequential OS update for {len(clean_ids)} dashboard Pi(s).",
                    "started_at": started_at,
                    "updated_at": started_at,
                    "finished_at": "",
                }
            )
        Thread(
            target=self._os_update_batch_worker,
            args=(clean_ids, names),
            daemon=True,
            name="os-update-batch",
        ).start()
        self.log_activity(
            "OS Updates",
            f"Started sequential Raspberry Pi OS update for {len(clean_ids)} dashboard Pi(s).",
            details={"device_ids": clean_ids},
        )
        return self.get_os_update_batch_status()

    def cancel_os_update_batch(self):
        status = self.get_os_update_batch_status()
        if status.get("state") != "running":
            return status
        self.os_update_batch_cancel.set()
        self._set_os_update_batch(
            message="Cancellation requested. The current Pi will finish safely; remaining Pis will be skipped."
        )
        self.log_activity(
            "OS Updates",
            "OS update rollout cancellation requested. The current Pi will not be interrupted.",
            level="warning",
        )
        return self.get_os_update_batch_status()

    def _device_os_update_status(self, device_id):
        with self.lock:
            device = self.devices.get(str(device_id), {})
            status = device.get("os_update_status", {})
            return dict(status) if isinstance(status, dict) else {}

    def _os_update_batch_worker(self, device_ids, names):
        results = {}
        completed = 0
        cancelled = False
        try:
            for position, device_id in enumerate(device_ids, start=1):
                if self.os_update_batch_cancel.is_set():
                    cancelled = True
                    break

                device_name = names.get(device_id, device_id)
                baseline = self._device_os_update_status(device_id)
                baseline_signature = (
                    str(baseline.get("updated_at") or ""),
                    str(baseline.get("started_at") or ""),
                    str(baseline.get("mode") or ""),
                    str(baseline.get("state") or ""),
                )
                self._set_os_update_batch(
                    current_device_id=device_id,
                    current_device_name=device_name,
                    message=f"Updating {device_name} ({position} of {len(device_ids)}).",
                )
                self.queue_command([device_id], "os_update_install")

                started = False
                start_deadline = monotonic() + OS_UPDATE_START_TIMEOUT_SECONDS
                run_deadline = monotonic() + OS_UPDATE_RUN_TIMEOUT_SECONDS
                final_status = {}
                while monotonic() < run_deadline:
                    status = self._device_os_update_status(device_id)
                    signature = (
                        str(status.get("updated_at") or ""),
                        str(status.get("started_at") or ""),
                        str(status.get("mode") or ""),
                        str(status.get("state") or ""),
                    )
                    state = str(status.get("state") or "").strip().lower()
                    if str(status.get("mode") or "") == "install" and signature != baseline_signature:
                        started = True
                    if started and state in OS_UPDATE_TERMINAL_STATES:
                        final_status = status
                        break
                    if not started and monotonic() > start_deadline:
                        final_status = {
                            "state": "failed",
                            "detail": "The dashboard Pi did not start the OS update command within five minutes.",
                        }
                        break
                    sleep(3)
                else:
                    final_status = {
                        "state": "failed",
                        "detail": "The dashboard Pi OS update exceeded four hours.",
                    }

                final_state = str(final_status.get("state") or "failed").strip().lower()
                success = final_state in {"complete", "current"}
                message = str(final_status.get("detail") or final_status.get("title") or final_state.title())
                results[device_id] = {
                    "name": device_name,
                    "state": final_state,
                    "success": success,
                    "message": message,
                }
                completed += 1
                self._set_os_update_batch(
                    completed=completed,
                    results=deepcopy(results),
                    message=f"{device_name}: {message}",
                )
                self.log_activity(
                    "OS Updates",
                    f"{device_name}: {message}",
                    level="info" if success else "error",
                    details={"device_id": device_id, "os_update_status": final_status},
                )

            if self.os_update_batch_cancel.is_set() and completed < len(device_ids):
                cancelled = True
            failures = sum(1 for result in results.values() if not result.get("success"))
            final_state = "cancelled" if cancelled else "complete"
            if cancelled:
                final_message = f"Rollout stopped after {completed} of {len(device_ids)} dashboard Pi(s)."
            elif failures:
                final_message = f"Rollout finished with {failures} dashboard Pi(s) needing attention."
            else:
                final_message = f"All {completed} dashboard Pi OS update(s) completed successfully."
            self._set_os_update_batch(
                state=final_state,
                completed=completed,
                current_device_id="",
                current_device_name="",
                results=deepcopy(results),
                message=final_message,
                finished_at=datetime.now().isoformat(timespec="seconds"),
            )
            self.log_activity(
                "OS Updates",
                final_message,
                level="warning" if cancelled or failures else "info",
            )
        except Exception as error:
            self._set_os_update_batch(
                state="failed",
                current_device_id="",
                current_device_name="",
                message=f"OS update rollout failed: {error}",
                finished_at=datetime.now().isoformat(timespec="seconds"),
            )
            self.log_exception("OS Updates", "OS update rollout failed", error)

    def _enqueue_alert(self, alert, device_ids):
        """Stamp notifications once in Manager enqueue order. Caller holds self.lock."""
        if not device_ids:
            return
        self._last_alert_order = max(self._last_alert_order + 1, time_ns())
        for device_id in device_ids:
            queued = dict(alert, queue_order=self._last_alert_order)
            self.alerts.setdefault(str(device_id), []).append(queued)

    def poll_alert(self, device_id):
        with self.lock:
            queue = self.alerts.setdefault(str(device_id), [])
            if not queue:
                return None
            alert = dict(queue.pop())
            alert["queue_remaining"] = len(queue)
        self.log_activity(
            "Notifications",
            f"Sent notification to Pi {device_id}: {alert.get('title') or alert.get('type') or 'Notification'}.",
            details={"device_id": str(device_id), "queue_remaining": alert.get("queue_remaining")},
        )
        return alert

    def clear_device_alerts(self, device_id):
        device_id = str(device_id or "").strip()
        if not device_id:
            return 0
        with self.lock:
            queue = self.alerts.setdefault(device_id, [])
            cleared = len(queue)
            queue.clear()
        if cleared:
            self.log_activity(
                "Notifications",
                f"Cleared {cleared} queued notification(s) for Pi {device_id}.",
                details={"device_id": device_id, "cleared": cleared},
            )
        return cleared

    def sleeping_screen_payload(self, screen, settings=None):
        sleep_settings = self.night_sleep_settings(settings)
        title = "Manager Sleeping"
        message = str(sleep_settings.get("text") or "Manager is sleeping\nBoards will wake in the morning")
        return {
            "title": title,
            "summary": {"Status": "Sleeping", "Wake": sleep_settings.get("end", "")},
            "rows": [],
            "out_rows": [],
            "in_rows": [],
            "message": message,
            "screen": screen,
        }

    def screen_payload(self, screen):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
        if self.sync_night_sleep(settings):
            payload = self.sleeping_screen_payload(screen, settings)
            payload["api_calls"] = CURRENT_RMS_API_COUNTER.snapshot()
            return payload
        with self.dashboard_lock:
            payload = deepcopy(self.dashboard.build(screen, settings))
        payload["daily_quote"] = self._daily_quote_screen_payload(settings)
        payload["api_calls"] = CURRENT_RMS_API_COUNTER.snapshot()
        return payload

    def all_screen_payloads(self):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
        if self.sync_night_sleep(settings):
            payloads = {
                screen: self.sleeping_screen_payload(screen, settings)
                for screen in SCREEN_NAMES
            }
            payloads["api_calls"] = CURRENT_RMS_API_COUNTER.snapshot()
            return payloads
        with self.dashboard_lock:
            payloads = {
                screen: deepcopy(self.dashboard.build(screen, settings))
                for screen in SCREEN_NAMES
            }
        payloads["daily_quote"] = self._daily_quote_screen_payload(settings)
        payloads["api_calls"] = CURRENT_RMS_API_COUNTER.snapshot()
        return payloads

    def _webhook_settings(self, settings):
        values = settings.get("alerts", {}).get("webhooks", {})
        return values if isinstance(values, dict) else {}

    def _webhook_target_ids(self, settings):
        webhook_settings = self._webhook_settings(settings)
        if not webhook_settings.get("enabled", False):
            return set()
        configured = webhook_settings.get("target_device_ids", [])
        if isinstance(configured, str):
            configured = [configured]
        return {
            str(device_id).strip()
            for device_id in (configured or [])
            if str(device_id).strip()
        }

    def enqueue_current_rms_webhook(self, payload, provided_secret):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
        config = self._webhook_settings(settings)
        expected_secret = str(config.get("receiver_secret") or "").strip()
        if not config.get("enabled") or not expected_secret:
            raise PermissionError("Current RMS webhook notifications are not enabled.")
        if not hmac.compare_digest(str(provided_secret or ""), expected_secret):
            raise PermissionError("Invalid webhook receiver secret.")
        if not isinstance(payload, dict) or not isinstance(payload.get("action"), dict):
            raise ValueError("A Current RMS action payload is required.")

        identity = webhook_payload_identity(payload)
        now = monotonic()
        with self.lock:
            self.webhook_events = {
                key: seen_at
                for key, seen_at in self.webhook_events.items()
                if now - seen_at < 24 * 60 * 60
            }
            duplicate = identity in self.webhook_events
            if not duplicate:
                self.webhook_events[identity] = now
        if duplicate:
            return {"ok": True, "accepted": False, "duplicate": True}

        batch_key = webhook_item_batch_key(payload)
        if batch_key:
            batch_size = self._queue_current_rms_webhook_batch(batch_key, payload)
            return {
                "ok": True,
                "accepted": True,
                "duplicate": False,
                "batched": True,
                "batch_size": batch_size,
            }

        Thread(
            target=self._process_current_rms_webhook,
            args=(deepcopy(payload),),
            daemon=True,
            name=f"current-rms-webhook-{identity[:12]}",
        ).start()
        return {"ok": True, "accepted": True, "duplicate": False}

    def _queue_current_rms_webhook_batch(self, batch_key, payload):
        now = monotonic()
        with self.lock:
            batch = self.webhook_item_batches.get(batch_key)
            if batch is None:
                batch = {
                    "first_at": now,
                    "count": 0,
                    "payload": {},
                    "timer": None,
                    "generation": 0,
                    "due_at": now,
                }
                self.webhook_item_batches[batch_key] = batch
            previous_timer = batch.get("timer")
            if previous_timer is not None:
                previous_timer.cancel()

            batch["count"] = int(batch.get("count", 0) or 0) + 1
            batch["payload"] = deepcopy(payload)
            due_at = min(
                now + WEBHOOK_ITEM_BATCH_IDLE_SECONDS,
                float(batch.get("first_at", now)) + WEBHOOK_ITEM_BATCH_MAX_SECONDS,
            )
            self.webhook_batch_generation += 1
            generation = self.webhook_batch_generation
            batch["generation"] = generation
            batch["due_at"] = due_at
            timer = Timer(
                max(0.01, due_at - now),
                self._flush_current_rms_webhook_batch,
                args=(batch_key, generation),
            )
            timer.daemon = True
            batch["timer"] = timer
            batch_size = batch["count"]
        timer.start()
        return batch_size

    def _flush_current_rms_webhook_batch(self, batch_key, generation):
        timer_to_start = None
        payload = None
        batch_count = 0
        with self.lock:
            batch = self.webhook_item_batches.get(batch_key)
            if not batch or int(batch.get("generation", 0) or 0) != int(generation):
                return
            remaining = float(batch.get("due_at", 0) or 0) - monotonic()
            if remaining > 0.02:
                timer_to_start = Timer(
                    remaining,
                    self._flush_current_rms_webhook_batch,
                    args=(batch_key, generation),
                )
                timer_to_start.daemon = True
                batch["timer"] = timer_to_start
            else:
                payload = deepcopy(batch.get("payload") or {})
                batch_count = max(1, int(batch.get("count", 1) or 1))
                self.webhook_item_batches.pop(batch_key, None)
        if timer_to_start is not None:
            timer_to_start.start()
            return
        if payload:
            self._process_current_rms_webhook(payload, batch_count=batch_count)

    def _process_current_rms_webhook(self, payload, batch_count=1):
        action = payload.get("action", {}) if isinstance(payload, dict) else {}
        action_label = str(action.get("action_type") or "unknown")
        action_id = str(action.get("id") or "")
        try:
            with self.lock:
                settings = self.store.load_settings()
                self.settings = settings
                selected_targets = self._webhook_target_ids(settings)
                known_targets = set(str(device_id) for device_id in self.devices)
            selected_targets &= known_targets
            if not selected_targets:
                self.log_activity(
                    "Webhooks",
                    f"Received Current RMS {action_label}, but no test screen is selected.",
                    level="warning",
                    details={"action_id": action_id},
                )
                return

            with self.dashboard_lock:
                alerts = self.dashboard.process_webhook(payload, settings)
            deliverable = [
                alert for alert in alerts if alert and (alert.get("show_popup") or alert.get("play_sound"))
            ]
            queued_count = 0
            with self.lock:
                for alert in deliverable:
                    routed = set(self._alert_target_device_ids(alert, self.devices, settings))
                    targets = sorted(selected_targets & routed)
                    self._enqueue_alert(dict(alert, notification_source="webhook"), targets)
                    queued_count += len(targets)
            self.log_activity(
                "Webhooks",
                (
                    f"Processed {batch_count} Current RMS {action_label} event(s) as one batch; "
                    f"queued {queued_count} test-screen notification(s)."
                    if batch_count > 1
                    else f"Processed Current RMS {action_label}; queued {queued_count} test-screen notification(s)."
                ),
                details={
                    "action_id": action_id,
                    "alerts_detected": len(alerts),
                    "batch_size": batch_count,
                    "target_ids": sorted(selected_targets),
                },
            )
        except Exception as error:
            self.log_exception("Webhooks", f"Current RMS {action_label} processing failed", error)

    def _daily_quote_screen_payload(self, settings):
        status = self.daily_quote.status(settings)
        return {
            "visible": bool(status.get("visible")),
            "quote": str(status.get("quote") or ""),
            "generated_for": str(status.get("generated_for") or ""),
            "stale": bool(status.get("stale")),
        }

    def daily_quote_status(self):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
        return self.daily_quote.status(settings)

    def refresh_daily_quote(self, force=False):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
        if not force and self.is_night_sleep_due(settings):
            return self.daily_quote.status(settings)
        result = self.daily_quote.ensure_current(settings, force=force)
        if result.get("generated"):
            self.log_activity(
                "Daily Quote",
                f"Generated the daily quote using {result.get('model') or 'OpenAI'}.",
                details={"generated_for": result.get("generated_for", "")},
            )
        elif result.get("attempted") and result.get("error"):
            self.log_activity(
                "Daily Quote",
                f"Could not generate the daily quote: {result.get('error')}",
                level="warning",
            )
        return result

    def generate_daily_quote(self):
        result = self.refresh_daily_quote(force=True)
        return {
            "success": bool(result.get("generated")),
            "message": (
                "A new daily quote was generated."
                if result.get("generated")
                else str(result.get("error") or "The daily quote could not be generated.")
            ),
            "status": result,
        }

    def _normalise_route_value(self, value):
        return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())

    def _route_targets_to_device_ids(self, route_targets, devices):
        if isinstance(route_targets, str):
            route_targets = [item.strip() for item in route_targets.split(",") if item.strip()]
        if not isinstance(route_targets, list):
            route_targets = []

        target_terms = {
            self._normalise_route_value(item)
            for item in route_targets
            if self._normalise_route_value(item)
        }
        if not target_terms:
            return []

        matched_ids = []
        for device_id, device in devices.items():
            exact_values = [
                device_id,
                device.get("id", ""),
            ]
            fuzzy_values = [
                device.get("name", ""),
                device.get("screen", ""),
            ]
            exact_terms = [self._normalise_route_value(value) for value in exact_values if str(value).strip()]
            fuzzy_terms = [self._normalise_route_value(value) for value in fuzzy_values if str(value).strip()]
            if any(route_term == device_term for route_term in target_terms for device_term in exact_terms):
                matched_ids.append(str(device_id))
                continue
            if any(
                route_term == device_term or route_term in device_term or device_term in route_term
                for route_term in target_terms
                for device_term in fuzzy_terms
            ):
                matched_ids.append(str(device_id))

        return matched_ids

    def _event_target_device_ids(self, alert, devices, settings):
        device_ids = [str(device_id) for device_id in devices.keys() if str(device_id).strip()]
        event_routes = settings.get("alerts", {}).get("event_routes", {})
        if not isinstance(event_routes, dict):
            return device_ids

        event_type = str(alert.get("type", "")).strip()
        if event_type not in event_routes:
            return device_ids

        return self._route_targets_to_device_ids(event_routes.get(event_type, []), devices)

    def _alert_target_device_ids(self, alert, devices, settings):
        device_ids = self._event_target_device_ids(alert, devices, settings)
        has_department_filter = "target_departments" in alert
        departments = [
            str(item).strip()
            for item in (alert.get("target_departments") or [])
            if str(item).strip()
        ]
        if not departments:
            return [] if has_department_filter else device_ids
        if ALL_DEPARTMENT_TARGET in departments:
            return device_ids
        if NO_DEPARTMENT_TARGET in departments:
            return []

        routing = settings.get("alerts", {}).get("department_routing", {}) or {}
        routes = routing.get("routes", {}) if isinstance(routing.get("routes", {}), dict) else {}
        department_targets = []
        for department in departments:
            department_key = self._normalise_route_value(department)
            for route_department, configured_targets in routes.items():
                if self._normalise_route_value(route_department) != department_key:
                    continue
                if isinstance(configured_targets, str):
                    configured_targets = [item.strip() for item in configured_targets.split(",") if item.strip()]
                if isinstance(configured_targets, list):
                    department_targets.extend(configured_targets)

        department_ids = self._route_targets_to_device_ids(department_targets, devices)
        return [device_id for device_id in device_ids if device_id in set(department_ids)]

    def _send_alert_emails(self, alerts, settings):
        sent_count = 0
        failed_count = 0
        for alert in alerts or []:
            if not alert or not alert_email_enabled(settings, alert):
                continue
            success, message = send_alert_email(settings, alert)
            title = alert.get("title") or alert.get("type") or "Warehouse Alert"
            if success:
                sent_count += 1
                self.log_activity("Email", f"Sent email for alert: {title}.", details={"message": message})
            else:
                failed_count += 1
                self.log_activity("Email", f"Email failed for alert {title}: {message}", level="error")
        return sent_count, failed_count

    def refresh_dashboard(self):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
        if self.sync_night_sleep(settings):
            return
        started = monotonic()
        self.log_activity("Current RMS", "Refresh started.")
        try:
            with self.dashboard_lock:
                _, new_alerts = self.dashboard.refresh_data(settings)
                last_error = str(getattr(self.dashboard, "_last_error", "") or "").strip()
        except Exception as error:
            elapsed_ms = int((monotonic() - started) * 1000)
            self.log_exception("Current RMS", f"Refresh crashed after {elapsed_ms}ms", error)
            return
        elapsed_ms = int((monotonic() - started) * 1000)
        if last_error:
            self.log_activity(
                "Current RMS",
                f"Refresh failed after {elapsed_ms}ms: {last_error}",
                level="error",
            )
        else:
            self.log_activity(
                "Current RMS",
                f"Refresh finished in {elapsed_ms}ms.",
                details={"alerts_detected": len(new_alerts or [])},
            )
        if not new_alerts:
            return

        self._send_alert_emails(new_alerts, settings)

        deliverable = [
            alert
            for alert in new_alerts
            if alert and (alert.get("show_popup") or alert.get("play_sound"))
        ]
        if not deliverable:
            self.log_activity(
                "Notifications",
                f"{len(new_alerts)} alert event(s) detected but none were deliverable by current settings.",
            )
            return

        queued_count = 0
        target_ids = set()
        delivery_details = []
        with self.lock:
            webhook_targets = self._webhook_target_ids(settings)
            for alert in deliverable:
                device_ids = self._alert_target_device_ids(alert, self.devices, settings)
                device_ids = [device_id for device_id in device_ids if device_id not in webhook_targets]
                delivery_details.append(
                    {
                        "type": alert.get("type"),
                        "title": alert.get("title") or alert.get("type") or "Notification",
                        "target_departments": alert.get("target_departments", []),
                        "target_ids": sorted(device_ids),
                    }
                )
                self._enqueue_alert(alert, device_ids)
                target_ids.update(str(device_id) for device_id in device_ids)
                queued_count += len(device_ids)
        delivery_label = "delivery" if queued_count == 1 else "deliveries"
        self.log_activity(
            "Notifications",
            f"Queued {queued_count} notification {delivery_label} for {len(target_ids)} Pi screen(s).",
            details={
                "notifications": delivery_details,
                "target_ids": sorted(target_ids),
            },
        )

    def send_test_notification(
        self,
        title,
        message,
        sound_name="",
        play_sound=True,
        show_popup=True,
        device_ids=None,
    ):
        with self.lock:
            settings = self.store.load_settings()
            self.settings = settings
            target_ids = [str(device_id) for device_id in (device_ids or self.devices.keys()) if str(device_id)]

        if not target_ids:
            self.log_activity("Notifications", "Test notification failed because no Pis are registered.", level="warning")
            return False, "No Pi screens are registered yet."

        with self.dashboard_lock:
            alert = self.dashboard.create_manual_alert(
                title=title,
                message=message,
                settings=settings,
                sound_name=sound_name,
                play_sound=play_sound,
                show_popup=show_popup,
            )

        if not alert:
            self.log_activity("Notifications", "Test notification failed because the message was empty.", level="warning")
            return False, "Enter some notification text first."

        with self.lock:
            self._enqueue_alert(alert, target_ids)

        self.log_activity(
            "Notifications",
            f"Queued test notification for {len(target_ids)} Pi screen(s): {alert.get('title')}.",
            details={
                "device_ids": target_ids,
                "show_popup": alert.get("show_popup"),
                "play_sound": alert.get("play_sound"),
                "sound": alert.get("sound"),
            },
        )
        return True, f"Queued a test notification for {len(target_ids)} Pi screen(s)."
