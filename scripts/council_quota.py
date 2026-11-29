"""Pure quota snapshot evaluation and human formatting for Council."""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

FIVE_HOUR_MINUTES = 300
WEEKLY_MINUTES = 10080
VALID_STATUSES = ("live", "unavailable", "unsupported", "skipped")
VALID_SCOPES = ("account", "group", "model", "unmapped")
_SEVERITY = {"near": 1, "critical": 2, "exhausted": 3}


def _is_num(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _is_pos_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _clean(value: object, max_len: int = 120) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= max_len else text[: max_len - 3].rstrip() + "..."


def _bucket_matches(bucket: dict, model_key: str | None) -> bool:
    scope = bucket.get("scope")
    if scope == "account":
        return True
    if scope not in ("group", "model") or not model_key:
        return False
    models = bucket.get("models")
    return isinstance(models, list) and any(
        isinstance(item, str) and item.strip().casefold() == model_key for item in models
    )


def _result(status: str = "unknown", bucket_ids: list[str] | None = None,
            blocking: list[dict] | None = None, worst: float | None = None,
            weekly: float | None = None) -> dict:
    return {
        "status": status,
        "bucket_ids": list(bucket_ids or []),
        "blocking_windows": list(blocking or []),
        "worst_used_percent": worst,
        "weekly_used_percent": weekly,
    }


def assess_quota(
    snapshot: dict | None,
    model: str | None,
    *,
    now: float | None = None,
    max_age: float = 60,
    near_percent: float = 80,
    critical_percent: float = 95,
) -> dict:
    """Assess whether a fresh live quota snapshot constrains a target model."""
    now_ts = time.time() if now is None else now
    if not (_is_num(now_ts) and _is_num(max_age) and max_age >= 0):
        raise ValueError("now and max_age must be finite numbers with max_age >= 0")
    if not (_is_num(near_percent) and _is_num(critical_percent)
            and 0 <= near_percent <= critical_percent <= 100):
        raise ValueError("thresholds must satisfy 0 <= near_percent <= critical_percent <= 100")

    if not isinstance(snapshot, dict) or snapshot.get("status") != "live":
        return _result()
    observed_at = snapshot.get("observed_at")
    buckets = snapshot.get("buckets")
    if not (_is_num(observed_at) and observed_at >= 0 and abs(now_ts - observed_at) <= max_age):
        return _result()
    if not isinstance(buckets, list):
        return _result()

    model_key = model.strip().casefold() if isinstance(model, str) and model.strip() else None
    bucket_ids: list[str] = []
    blocking: list[dict] = []
    worst_level: str | None = None
    worst_used: float | None = None
    weekly_used: float | None = None
    has_5h = has_weekly = has_unknown = False

    for bucket in buckets:
        if not isinstance(bucket, dict):
            has_unknown = True
            continue
        bucket_id = bucket.get("id")
        if not _bucket_matches(bucket, model_key):
            continue
        if not isinstance(bucket_id, str) or not bucket_id.strip():
            has_unknown = True
            continue
        if bucket_id not in bucket_ids:
            bucket_ids.append(bucket_id)

        windows = bucket.get("windows")
        if not isinstance(windows, list) or not windows:
            has_unknown = True
            continue
        observed_windows = set()
        for window in windows:
            if not isinstance(window, dict) or not _is_pos_int(window.get("duration_minutes")):
                has_unknown = True
                continue
            duration = window["duration_minutes"]
            resets_at = window.get("resets_at")
            if _is_num(resets_at) and resets_at <= now_ts:
                continue
            reset_valid = resets_at is None or _is_num(resets_at)

            raw_used = window.get("used_percent")
            used = float(raw_used) if _is_num(raw_used) and raw_used >= 0 else None
            if used is not None:
                worst_used = used if worst_used is None else max(worst_used, used)
                if duration == WEEKLY_MINUTES:
                    weekly_used = used if weekly_used is None else max(weekly_used, used)

            exhausted = window.get("exhausted")
            if exhausted is True or (used is not None and used >= 100):
                level = "exhausted"
            elif used is not None and used >= critical_percent:
                level = "critical"
            elif used is not None and used >= near_percent:
                level = "near"
            else:
                level = None

            if level is not None:
                blocking.append({
                    "bucket_id": bucket_id, "duration_minutes": duration, "used_percent": used,
                    "resets_at": resets_at if reset_valid else None, "exhausted": level == "exhausted",
                })
                if worst_level is None or _SEVERITY[level] > _SEVERITY[worst_level]:
                    worst_level = level
            elif used is not None and reset_valid and (exhausted is None or isinstance(exhausted, bool)):
                observed_windows.add(duration)
            else:
                has_unknown = True
        has_5h |= FIVE_HOUR_MINUTES in observed_windows
        has_weekly |= WEEKLY_MINUTES in observed_windows
        if bucket["scope"] in ("account", "group"):
            has_unknown |= not {FIVE_HOUR_MINUTES, WEEKLY_MINUTES}.issubset(observed_windows)

    status = worst_level or ("healthy" if has_5h and has_weekly and not has_unknown else "unknown")
    return _result(status, bucket_ids, blocking, worst_used, weekly_used)


def _duration_label(minutes: object) -> str:
    if not _is_pos_int(minutes):
        return "unknown-window"
    if minutes == FIVE_HOUR_MINUTES:
        return "5h"
    if minutes == WEEKLY_MINUTES:
        return "weekly"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def _format_reset_utc(resets_at: object) -> str:
    if not _is_num(resets_at):
        return "resets unknown"
    try:
        dt = datetime.fromtimestamp(resets_at, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return "resets unknown"
    return f"resets {dt.strftime('%Y-%m-%d %H:%M UTC')}"


def _format_window(label: str, window: dict) -> str:
    raw_used = window.get("used_percent")
    used = float(raw_used) if _is_num(raw_used) and raw_used >= 0 else None
    exhausted = window.get("exhausted") is True
    if used is not None:
        rem = max(0.0, 100.0 - used)
        pct = f"{rem:.1f}".rstrip("0").rstrip(".") + "% left"
        state = f"{pct} (exhausted)" if exhausted and rem > 0 else pct
    elif exhausted:
        state = "exhausted (remaining unknown)"
    else:
        state = "remaining unknown"
    return f"{label} {state} ({_format_reset_utc(window.get('resets_at'))})"


def quota_lines(snapshot: dict | None) -> list[str]:
    """Render concise human-readable quota lines without echoing raw provider output."""
    if not isinstance(snapshot, dict):
        return ["quota: unavailable"]
    status = snapshot.get("status") if snapshot.get("status") in VALID_STATUSES else "unavailable"
    source = _clean(snapshot.get("source")) or "quota"
    reason = _clean(snapshot.get("reason"))
    buckets = snapshot.get("buckets")
    valid = [b for b in buckets if isinstance(b, dict)] if isinstance(buckets, list) else []

    if status != "live" or not valid:
        detail = f" ({reason})" if reason else (" (no buckets)" if status == "live" else "")
        return [f"{source}: {status}{detail}"]

    lines: list[str] = []
    for bucket in valid:
        name = _clean(bucket.get("label")) or _clean(bucket.get("id")) or "bucket"
        scope = bucket.get("scope") if bucket.get("scope") in VALID_SCOPES else "unmapped"
        models_raw = bucket.get("models")
        models = [_clean(m, 64) for m in models_raw if _clean(m, 64)] if isinstance(models_raw, list) else []
        scope_part = f"{scope}: {', '.join(models)}" if models else scope

        raw_windows = bucket.get("windows")
        windows = [w for w in raw_windows if isinstance(w, dict)] if isinstance(raw_windows, list) else []
        five_h = [w for w in windows if _is_pos_int(w.get("duration_minutes")) and w["duration_minutes"] == FIVE_HOUR_MINUTES]
        weekly = [w for w in windows if _is_pos_int(w.get("duration_minutes")) and w["duration_minutes"] == WEEKLY_MINUTES]
        others = [w for w in windows if not (_is_pos_int(w.get("duration_minutes")) and w["duration_minutes"] in (FIVE_HOUR_MINUTES, WEEKLY_MINUTES))]

        parts = [_format_window("5h", w) for w in five_h] or ["5h missing"]
        parts.extend([_format_window("weekly", w) for w in weekly] or ["weekly missing"])
        parts.extend(_format_window(_duration_label(w.get("duration_minutes")), w) for w in others)
        lines.append(f"{name} [{scope_part}]: {'; '.join(parts)}")
    return lines
