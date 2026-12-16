"""Shift-aware single daily push scheduler and mainline content loader."""

from __future__ import annotations

import datetime
import json
import logging
import os
from typing import Any

from habit_store import ALTERNATE_WEEKDAYS, BOT_DIR, SG_TZ, HabitStore, now_sg

logger = logging.getLogger(__name__)

VALID_SHIFTS = ("early", "late", "rest")

# Backward compatibility for legacy configs/DB rows that still contain "night"
SHIFT_ALIASES: dict[str, str] = {
    "night": "late",
}

SHIFT_LABELS: dict[str, str] = {
    "early": "早班版",
    "late": "晚班版",
    "rest": "休息版",
}

DEFAULT_PUSH_TIME_BY_SHIFT: dict[str, str] = {
    "early": "06:30",
    "late": "16:00",
    "rest": "10:00",
}

DEFAULT_SHIFT = "rest"
DEFAULT_SCHEDULE_PATH = os.path.join(BOT_DIR, "shift_schedule.json")
DEFAULT_MAINLINE_PATH = os.path.join(BOT_DIR, "mainline.json")


def normalize_shift(shift_type: str | None) -> str | None:
    """Normalize shift type, mapping legacy 'night' alias to 'late'."""
    if not isinstance(shift_type, str):
        return None
    cleaned = shift_type.strip().lower()
    if cleaned in VALID_SHIFTS:
        return cleaned
    return SHIFT_ALIASES.get(cleaned)


def load_shift_config(path: str | None = None) -> dict[str, Any]:
    """Load shift_schedule.json with safe fallback to defaults and 'night' -> 'late' compatibility."""
    target = path or DEFAULT_SCHEDULE_PATH
    config: dict[str, Any] = {
        "push_time_by_shift": dict(DEFAULT_PUSH_TIME_BY_SHIFT),
        "default_shift": DEFAULT_SHIFT,
        "dates": {},
    }
    if not os.path.exists(target):
        return config
    try:
        with open(target, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            times = raw.get("push_time_by_shift")
            if isinstance(times, dict):
                merged_times = dict(DEFAULT_PUSH_TIME_BY_SHIFT)
                # Apply legacy alias first so explicit 'late' wins if both exist
                if "night" in times and isinstance(times["night"], str) and ":" in times["night"]:
                    merged_times["late"] = times["night"].strip()
                for k, v in times.items():
                    if k in VALID_SHIFTS and isinstance(v, str) and ":" in v:
                        merged_times[k] = v.strip()
                config["push_time_by_shift"] = merged_times
            norm_default = normalize_shift(raw.get("default_shift"))
            if norm_default:
                config["default_shift"] = norm_default
            dates = raw.get("dates")
            if isinstance(dates, dict):
                parsed_dates: dict[str, str] = {}
                for k, v in dates.items():
                    norm_v = normalize_shift(v)
                    if norm_v:
                        parsed_dates[str(k).strip()] = norm_v
                config["dates"] = parsed_dates
    except Exception as e:
        logger.warning(f"Failed to load shift schedule from {target}, using defaults: {e}")
    return config


def load_mainline(path: str | None = None) -> dict[str, str] | None:
    """Load mainline.json ({title, url, updated_at}). Returns None if missing, empty, or invalid."""
    target = path or DEFAULT_MAINLINE_PATH
    if not os.path.exists(target):
        return None
    try:
        with open(target, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return None
        title = str(raw.get("title") or "").strip()
        url = str(raw.get("url") or "").strip()
        updated_at = str(raw.get("updated_at") or "").strip()
        if not title and not url:
            return None
        return {"title": title, "url": url, "updated_at": updated_at}
    except Exception as e:
        logger.warning(f"Failed to load mainline config from {target}: {e}")
        return None


def save_mainline(
    title: str,
    url: str | None = None,
    now: datetime.datetime | None = None,
    path: str | None = None,
) -> dict[str, str]:
    """Write mainline.json with updated_at timestamp (preserving existing url if url is None)."""
    target = path or DEFAULT_MAINLINE_PATH
    existing = load_mainline(target) or {}
    final_url = existing.get("url", "") if url is None else url.strip()
    ts = (now.astimezone(SG_TZ) if now is not None else now_sg()).isoformat()
    payload = {
        "title": title.strip(),
        "url": final_url,
        "updated_at": ts,
    }
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload


def touch_mainline(
    now: datetime.datetime | None = None,
    path: str | None = None,
) -> dict[str, str] | None:
    """Refresh updated_at in mainline.json without changing title/url."""
    existing = load_mainline(path)
    if not existing:
        return None
    return save_mainline(
        title=existing.get("title", ""),
        url=existing.get("url", ""),
        now=now,
        path=path,
    )


def is_mainline_stale(
    mainline: dict[str, str] | None,
    now: datetime.datetime | None = None,
    max_age_days: int = 14,
) -> bool:
    """Return True if mainline has updated_at older than max_age_days (> 14 days)."""
    if not mainline:
        return False
    raw_ts = (mainline.get("updated_at") or "").strip()
    if not raw_ts:
        return False
    try:
        updated_dt = datetime.datetime.fromisoformat(raw_ts)
        if updated_dt.tzinfo is None:
            updated_dt = updated_dt.replace(tzinfo=SG_TZ)
        current = now.astimezone(SG_TZ) if now is not None else now_sg()
        return (current - updated_dt) > datetime.timedelta(days=max_age_days)
    except Exception:
        return False


def resolve_shift_for_date(
    date_str: str,
    store: HabitStore,
    config: dict[str, Any] | None = None,
) -> str:
    """Resolve shift for date_str. Priority: shift_overrides > dates config > default_shift."""
    override = normalize_shift(store.get_shift_override(date_str))
    if override:
        return override

    cfg = config if config is not None else load_shift_config()
    date_shift = normalize_shift((cfg.get("dates") or {}).get(date_str))
    if date_shift:
        return date_shift

    default_shift = normalize_shift(cfg.get("default_shift", DEFAULT_SHIFT))
    return default_shift or DEFAULT_SHIFT


def get_push_time_str(
    shift_type: str,
    config: dict[str, Any] | None = None,
    store: HabitStore | None = None,
) -> str:
    """Get HH:MM push time for the given shift type (applying any auto-tuned adjustment in habit.db)."""
    norm = normalize_shift(shift_type) or DEFAULT_SHIFT
    if store is not None:
        adj = store.get_shift_time_adjustments().get(norm)
        if adj and adj.get("adjusted_time"):
            return adj["adjusted_time"]
    cfg = config if config is not None else load_shift_config()
    times = cfg.get("push_time_by_shift") or DEFAULT_PUSH_TIME_BY_SHIFT
    return times.get(norm, DEFAULT_PUSH_TIME_BY_SHIFT.get(norm, "10:00"))


def parse_target_datetime(date_str: str, time_str: str) -> datetime.datetime:
    """Parse YYYY-MM-DD and HH:MM into a timezone-aware Asia/Singapore datetime."""
    hour_str, minute_str = time_str.strip().split(":")
    d = datetime.date.fromisoformat(date_str)
    return datetime.datetime(d.year, d.month, d.day, int(hour_str), int(minute_str), tzinfo=SG_TZ)


def should_send_daily_push(
    store: HabitStore,
    now: datetime.datetime | None = None,
    config: dict[str, Any] | None = None,
    window_hours: int = 4,
) -> tuple[bool, str, str]:
    """Determine whether the single daily push should fire right now.

    Returns (should_send, shift_type, reason):
    - cadence_paused: auto-paused or user-paused via /pause
    - cadence_alternate_skip: in alternate mode (Mon/Wed/Fri) and today is not a push day
    - already_pushed: push_log already has today's entry
    - before_target: current time < target push time
    - window_expired: current time > target push time + window_hours (skip whole day, no catch-up)
    - ready: within [target, target + window_hours]
    """
    current = now.astimezone(SG_TZ) if now is not None else now_sg()
    date_str = current.strftime("%Y-%m-%d")
    cfg = config if config is not None else load_shift_config()
    shift_type = resolve_shift_for_date(date_str, store, cfg)

    cadence = store.get_cadence_state()
    if cadence["mode"] == "paused":
        return False, shift_type, "cadence_paused"
    if cadence["mode"] == "alternate" and current.weekday() not in ALTERNATE_WEEKDAYS:
        return False, shift_type, "cadence_alternate_skip"

    if store.has_pushed_today(date_str):
        return False, shift_type, "already_pushed"

    time_str = get_push_time_str(shift_type, cfg, store=store)
    target_dt = parse_target_datetime(date_str, time_str)
    if current < target_dt:
        return False, shift_type, "before_target"

    if current > target_dt + datetime.timedelta(hours=window_hours):
        return False, shift_type, "window_expired"

    return True, shift_type, "ready"


def build_daily_card_text(
    shift_type: str,
    mainline: dict[str, str] | None = None,
    statuses: dict[str, str | None] | None = None,
    reduced_notice: bool = False,
    now: datetime.datetime | None = None,
) -> str:
    """Build the v2 single daily habit card message (content-first, no task-name nagging)."""
    norm_shift = normalize_shift(shift_type) or DEFAULT_SHIFT
    label = SHIFT_LABELS.get(norm_shift, SHIFT_LABELS[DEFAULT_SHIFT])
    if is_mainline_stale(mainline, now=now, max_age_days=14):
        mainline_line = "1. 主线 5 分钟：打开课程，继续下一节"
    elif mainline and (mainline.get("title") or mainline.get("url")):
        parts = [p for p in (mainline.get("title", "").strip(), mainline.get("url", "").strip()) if p]
        mainline_line = f"1. 主线 5 分钟：{' '.join(parts)}"
    else:
        mainline_line = "1. 主线 5 分钟：打开你正在学的那一节"

    lines = [
        f"🌅 今天就两件小事（{label}）",
        mainline_line,
        "2. 停顿 2 分钟：放下手机，看窗外",
    ]

    if statuses:
        status_badges = []
        for hid, name in (("mainline", "主线"), ("pause", "停顿")):
            st = statuses.get(hid)
            if st == "done":
                status_badges.append(f"{name} ✅")
            elif st == "skipped":
                status_badges.append(f"{name} ⏭")
            else:
                status_badges.append(f"{name} ⬜")
        lines.append("")
        lines.append("今日状态：" + " · ".join(status_badges))

    if reduced_notice:
        lines.append("")
        lines.append(
            "ℹ️ 最近连续 3 天未响应，已自动降为隔天推（周一/三/五）。发 /daily 可恢复每天，发 /pause 可暂停推送。"
        )

    return "\n".join(lines)
