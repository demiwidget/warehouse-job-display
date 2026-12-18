import json
import os
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "manager_data"
SETTINGS_FILE = DATA_DIR / "settings.json"
DEVICES_FILE = DATA_DIR / "devices.json"

DEFAULT_SETTINGS = {
    "server": {
        "host": "0.0.0.0",
        "port": 8765,
    },
    "maintenance": {
        "text": "Maintenance in progress\nPlease wait",
        "background": "#050505",
        "foreground": "#ffffff",
    },
    "night_sleep": {
        "enabled": False,
        "start": "19:00",
        "end": "06:00",
        "text": "Manager is sleeping\nBoards will wake in the morning",
        "background": "#02060a",
        "foreground": "#b7f7d4",
    },
    "connection_watchdog": {
        "enabled": False,
        "failure_minutes": 10,
        "cooldown_minutes": 60,
    },
    "office_gift": {
        "enabled": True,
        "button_text": "Send a gift to the office",
        "sender_device_ids": ["*"],
        "recipient_device_ids": [],
        "cooldown_seconds": 10,
        "sound_files": [
            "office-gift-01.wav",
            "office-gift-02.wav",
            "office-gift-03.wav",
            "office-gift-04.wav",
            "office-gift-05.wav",
            "office-gift-06.wav",
        ],
    },
    "scan_leaderboard": {
        "enabled": False,
        "title": "Scanned Leaderboard",
        "visible_device_ids": ["*"],
        "signing_secret": "",
        "max_rows": 12,
    },
    "daily_quote": {
        "enabled": True,
        "api_key": "",
        "model": "gpt-6-luna",
        "company_name": "Limelite Lighting",
        "management_names": "Dave, Ed and Matt",
        "prompt": (
            "Make it witty, dry, sarcastic, sassy and genuinely funny while staying safe for work. "
            "Use affectionate management banter rather than insults. Reference lighting hire, live events, "
            "warehouse life or behind-the-scenes production chaos when it fits. Keep it punchy and memorable."
        ),
        "signature": "— created by AI",
    },
    "current_rms": {
        "api_base": "https://api.current-rms.com/api/v1",
        "api_key": "",
        "subdomain": "",
        "view_id": "",
        "per_page": 48,
        "max_pages": 2,
        "api_workers": 12,
        "hydrate_opportunities": True,
        "opportunity_includes": [
            "owner",
            "member",
        ],
        "item_detail_limit": 12,
        "views": {
            "today_out": "1000063",
            "today_in": "1000065",
            "tomorrow_out": "1000064",
            "tomorrow_in": "1000066",
            "prep": "1000067",
            "outstanding": "1000070",
            "unreturned": "1000078",
        },
        "quarantines": {
            "enabled": True,
            "department_field": "department_responsible_for_repair",
            "per_page": 100,
            "max_pages": 20,
            "active_only": True,
            "excluded_department_ids": [
                "1000067",
            ],
            "department_mappings": {
                "1000055": "Technology",
                "1000056": "TV Lights",
                "1000057": "Rigging",
                "1000058": "Power",
                "1000059": "3rd Party",
                "1000090": "Adam Baker Repairs",
            },
        },
        "inspections": {
            "enabled": True,
            "department_field": "prep_department",
            "due_within_days": 0,
            "refresh_minutes": 15,
            "catalog_refresh_hours": 24,
            "show_unassigned": True,
            "excluded_department_ids": [],
            "department_mappings": {
                "1000083": "Power",
                "1000012": "Rigging",
                "1000010": "Technology",
                "1000011": "TV Lights",
            },
            "request_gap_seconds": 1.5,
            "max_catalog_pages": 100,
            "product_batch_size": 40,
            "result_batch_size": 50,
        },
        "excluded_item_ids": [
            "691109",
            "691110",
            "741400",
            "741401",
        ],
        "collection_locations": {
            "1000046": "Harpers Farm",
            "1000047": "Iden Green Farm",
        },
    },
    "alerts": {
        "poll_seconds": 300,
        "startup_sound_suppress_seconds": 20,
        "quiet_hours_start": 21,
        "quiet_hours_end": 7,
        "history_limit": 500,
        "event_routes": {},
        "webhooks": {
            "enabled": False,
            "receiver_secret": "",
            "target_device_ids": [],
        },
        "email": {
            "enabled": False,
            "smtp_host": "",
            "smtp_port": 587,
            "smtp_security": "starttls",
            "username": "",
            "password": "",
            "from_address": "",
            "from_name": "Warehouse Dashboard",
            "recipients": [],
            "subject_template": "Warehouse alert: {alert_title}",
            "body_template": (
                "{alert_title}\n\n"
                "{alert_details}\n\n"
                "Job: {job_name}\n"
                "Job Number: {job_number}\n"
                "Client: {client}\n"
                "Owner: {owner}\n"
                "Returned At: {returned_at}\n"
            ),
        },
        "department_routing": {
            "enabled": True,
            "field_names": [
                "prep_department",
            ],
            "send_unknown_to_all": True,
            "routes": {
                "1000083": [
                    "power",
                ],
                "1000012": [
                    "rigging",
                ],
                "1000010": [
                    "technology",
                ],
                "1000011": [
                    "tv lights",
                ],
            },
        },
        "event_types": {
            "new_job_today": {
                "enabled": True,
                "show_popup": True,
                "play_sound": True,
                "delivery_mode": "popup_sound",
                "send_email": False,
                "sound": "job-today.wav",
            },
            "new_job_tomorrow": {
                "enabled": True,
                "show_popup": True,
                "play_sound": True,
                "delivery_mode": "popup_sound",
                "send_email": False,
                "sound": "job-tomorrow.wav",
            },
            "new_job_next_7_days": {
                "enabled": True,
                "show_popup": True,
                "play_sound": True,
                "delivery_mode": "popup_sound",
                "send_email": False,
                "sound": "next-7-days.wav",
            },
            "job_returned": {
                "enabled": True,
                "show_popup": True,
                "play_sound": True,
                "delivery_mode": "popup_sound",
                "send_email": True,
                "sound": "job-returned.wav",
            },
            "job_changed_today": {
                "enabled": True,
                "show_popup": True,
                "play_sound": True,
                "delivery_mode": "popup_sound",
                "send_email": False,
                "sound": "job-changes.wav",
            },
            "job_changed_tomorrow": {
                "enabled": True,
                "show_popup": True,
                "play_sound": True,
                "delivery_mode": "popup_sound",
                "send_email": False,
                "sound": "job-changes.wav",
            },
            "job_changed_next_7_days": {
                "enabled": True,
                "show_popup": True,
                "play_sound": True,
                "delivery_mode": "popup_sound",
                "send_email": False,
                "sound": "job-changes.wav",
            },
        },
    },
}

DEPRECATED_QUARANTINE_DEPARTMENT_IDS = {"1000067"}
LEGACY_QUARANTINE_DEPARTMENT_NAMES = {
    "1000055": {"Department 1", "Department 1000055"},
    "1000067": {"Technology", "Department 1000067"},
}
DEFAULT_PREP_DEPARTMENT_ROUTES = DEFAULT_SETTINGS["alerts"]["department_routing"]["routes"]
LEGACY_PREP_ROUTE_KEYS = {
    "power": "1000083",
    "rigging": "1000012",
    "technology": "1000010",
    "tv lights": "1000011",
    "tvlights": "1000011",
}


def _merge_defaults(defaults, values):
    merged = deepcopy(defaults)
    for key, value in (values or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_defaults(merged[key], value)
        else:
            merged[key] = value
    return merged


def _route_key_lookup(value):
    return "".join(character for character in str(value or "").strip().lower() if character.isalnum())


def _migrate_settings(settings):
    scan_leaderboard = settings.get("scan_leaderboard", {})
    if not isinstance(scan_leaderboard, dict):
        scan_leaderboard = {}
    scan_leaderboard["enabled"] = bool(scan_leaderboard.get("enabled", False))
    scan_leaderboard["title"] = (
        str(scan_leaderboard.get("title") or "Scanned Leaderboard").strip()
        or "Scanned Leaderboard"
    )
    visible_device_ids = scan_leaderboard.get("visible_device_ids", [])
    if isinstance(visible_device_ids, str):
        visible_device_ids = [visible_device_ids]
    if not isinstance(visible_device_ids, list):
        visible_device_ids = []
    scan_leaderboard["visible_device_ids"] = list(
        dict.fromkeys(str(value).strip() for value in visible_device_ids if str(value).strip())
    )
    scan_leaderboard["signing_secret"] = str(scan_leaderboard.get("signing_secret") or "").strip()
    try:
        scan_leaderboard["max_rows"] = max(
            3,
            min(50, int(scan_leaderboard.get("max_rows", 12) or 12)),
        )
    except (TypeError, ValueError):
        scan_leaderboard["max_rows"] = 12
    settings["scan_leaderboard"] = scan_leaderboard

    office_gift = settings.get("office_gift", {})
    if not isinstance(office_gift, dict):
        office_gift = {}
    office_gift["enabled"] = bool(office_gift.get("enabled", True))
    office_gift["button_text"] = (
        str(office_gift.get("button_text") or "Send a gift to the office").strip()
        or "Send a gift to the office"
    )
    for key in ("sender_device_ids", "recipient_device_ids", "sound_files"):
        values = office_gift.get(key, [])
        if isinstance(values, str):
            values = [item.strip() for item in values.split(",") if item.strip()]
        if not isinstance(values, list):
            values = []
        office_gift[key] = list(dict.fromkeys(str(item).strip() for item in values if str(item).strip()))
    try:
        office_gift["cooldown_seconds"] = max(3, min(300, int(office_gift.get("cooldown_seconds", 10))))
    except (TypeError, ValueError):
        office_gift["cooldown_seconds"] = 10
    settings["office_gift"] = office_gift

    daily_quote = settings.get("daily_quote", {})
    if not isinstance(daily_quote, dict):
        daily_quote = {}
    quote_defaults = DEFAULT_SETTINGS["daily_quote"]
    daily_quote["enabled"] = bool(daily_quote.get("enabled", True))
    daily_quote["api_key"] = str(daily_quote.get("api_key") or "").strip()
    for key in ("model", "company_name", "management_names", "prompt", "signature"):
        daily_quote[key] = str(daily_quote.get(key) or quote_defaults[key]).strip() or quote_defaults[key]
    settings["daily_quote"] = daily_quote

    quarantine_settings = settings.get("current_rms", {}).get("quarantines", {})
    mappings = quarantine_settings.get("department_mappings", {})
    if not isinstance(mappings, dict):
        mappings = {}
    default_mappings = DEFAULT_SETTINGS["current_rms"]["quarantines"]["department_mappings"]
    excluded_ids = quarantine_settings.get("excluded_department_ids", [])
    if isinstance(excluded_ids, str):
        excluded_ids = [item.strip() for item in excluded_ids.split(",") if item.strip()]
    if not isinstance(excluded_ids, list):
        excluded_ids = []
    excluded_ids = {str(item).strip() for item in excluded_ids if str(item).strip()}
    excluded_ids.update(DEPRECATED_QUARANTINE_DEPARTMENT_IDS)
    quarantine_settings["excluded_department_ids"] = sorted(excluded_ids)
    for department_id in DEPRECATED_QUARANTINE_DEPARTMENT_IDS:
        mappings.pop(department_id, None)
    for department_id, default_name in default_mappings.items():
        current_name = str(mappings.get(department_id, "")).strip()
        old_placeholder = f"Department {department_id}"
        legacy_names = LEGACY_QUARANTINE_DEPARTMENT_NAMES.get(department_id, set())
        if not current_name or current_name == old_placeholder or current_name in legacy_names:
            mappings[department_id] = default_name
    quarantine_settings["department_mappings"] = mappings

    alerts = settings.get("alerts", {})
    routing = alerts.get("department_routing", {})
    if not isinstance(routing, dict):
        routing = {}
    field_names = routing.get("field_names", [])
    if isinstance(field_names, str):
        field_names = [item.strip() for item in field_names.split(",") if item.strip()]
    if not isinstance(field_names, list):
        field_names = []
    routing["field_names"] = [str(item).strip() for item in field_names if str(item).strip()]

    routes = routing.get("routes", {})
    if not isinstance(routes, dict):
        routes = {}
    clean_routes = {}
    for department, targets in routes.items():
        department_name = str(department).strip()
        if not department_name:
            continue
        department_name = LEGACY_PREP_ROUTE_KEYS.get(_route_key_lookup(department_name), department_name)
        if isinstance(targets, str):
            targets = [item.strip() for item in targets.split(",") if item.strip()]
        if not isinstance(targets, list):
            targets = []
        clean_targets = [str(item).strip() for item in targets if str(item).strip()]
        clean_routes.setdefault(department_name, [])
        for target in clean_targets:
            if target not in clean_routes[department_name]:
                clean_routes[department_name].append(target)
    routing["routes"] = clean_routes
    for department_id, default_targets in DEFAULT_PREP_DEPARTMENT_ROUTES.items():
        clean_routes.setdefault(department_id, list(default_targets))
    routing["enabled"] = bool(routing.get("enabled", True))
    routing["send_unknown_to_all"] = bool(routing.get("send_unknown_to_all", True))
    alerts["department_routing"] = routing

    event_routes = alerts.get("event_routes", {})
    if not isinstance(event_routes, dict):
        event_routes = {}
    clean_event_routes = {}
    for event_key, targets in event_routes.items():
        event_name = str(event_key).strip()
        if not event_name:
            continue
        if isinstance(targets, str):
            targets = [item.strip() for item in targets.split(",") if item.strip()]
        if not isinstance(targets, list):
            targets = []
        clean_event_routes[event_name] = []
        for target in [str(item).strip() for item in targets if str(item).strip()]:
            if target not in clean_event_routes[event_name]:
                clean_event_routes[event_name].append(target)
    alerts["event_routes"] = clean_event_routes

    webhooks = alerts.get("webhooks", {})
    if not isinstance(webhooks, dict):
        webhooks = {}
    targets = webhooks.get("target_device_ids", [])
    if isinstance(targets, str):
        targets = [targets]
    if not isinstance(targets, list):
        targets = []
    clean_targets = list(dict.fromkeys(str(item).strip() for item in targets if str(item).strip()))
    webhooks["enabled"] = bool(webhooks.get("enabled", False))
    webhooks["receiver_secret"] = str(webhooks.get("receiver_secret") or "").strip()
    webhooks["target_device_ids"] = clean_targets[:1]
    alerts["webhooks"] = webhooks
    return settings


def _atomic_write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_name = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        Path(temp_name).replace(path)
    finally:
        if temp_name:
            try:
                Path(temp_name).unlink(missing_ok=True)
            except Exception:
                pass


class SettingsStore:
    def __init__(self, settings_file=SETTINGS_FILE, devices_file=DEVICES_FILE):
        self.settings_file = Path(settings_file)
        self.devices_file = Path(devices_file)
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)

    def load_settings(self):
        if not self.settings_file.exists():
            self.save_settings(DEFAULT_SETTINGS)
            return deepcopy(DEFAULT_SETTINGS)

        try:
            data = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        safe_settings = _migrate_settings(_merge_defaults(DEFAULT_SETTINGS, data))
        if safe_settings != data:
            _atomic_write_text(self.settings_file, json.dumps(safe_settings, indent=2))
        return safe_settings

    def save_settings(self, settings):
        safe_settings = _migrate_settings(_merge_defaults(DEFAULT_SETTINGS, settings))
        _atomic_write_text(self.settings_file, json.dumps(safe_settings, indent=2))
        return safe_settings

    def load_devices(self):
        if not self.devices_file.exists():
            return {}

        try:
            data = json.loads(self.devices_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

        if not isinstance(data, dict):
            return {}
        return data

    def save_devices(self, devices):
        _atomic_write_text(self.devices_file, json.dumps(devices, indent=2))
