def format_current_rms_quota(api_calls, compact=False):
    quota = (api_calls or {}).get("quota") or {}
    limit = quota.get("limit")
    remaining = quota.get("remaining")
    used = quota.get("used")
    if compact:
        text = f"RMS {int(used):,}/{int(limit):,} (10m)" if used is not None and limit is not None else "RMS quota unavailable"
    elif limit is None:
        text = "Current RMS org: quota unavailable"
    elif remaining is None or used is None:
        text = f"Current RMS org: {int(limit):,} / 10 min, usage unavailable"
    else:
        text = f"Current RMS org: {int(used):,}/{int(limit):,} used (10 min) | {int(remaining):,} left"
    if quota.get("stale"):
        text += " (last known)"
    retry = int(quota.get("retry_after_seconds") or 0)
    if retry:
        text += f" | rate limited {retry}s"
    return text
