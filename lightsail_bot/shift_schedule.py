"""Shift-aware single daily push scheduler and mainline content loader."""

from __future__ import annotations

import datetime
import json
import logging
import os
from typing import Any

from habit_store import BOT_DIR, SG_TZ, HabitStore, now_sg

logger = logging.getLogger(__name__)

VALID_SHIFTS = ("early", "late", "night", "rest")

SHIFT_LABELS: dict[str, str] = {
    "early": "早班版",
    "late": "晚班版",
    "night": "夜班版",
    "rest": "休息版",
}

DEFAULT_PUSH_TIME_BY_SHIFT: dict[str, str] = {
    "early": "15:30",
    "late": "10:00",
    "night": "16:00",
    "rest": "10:00",
}

DEFAULT_SHIFT = "rest"
DEFAULT_SCHEDULE_PATH = os.path.join(BOT_DIR, "shift_schedule.json")
DEFAULT_MAINLINE_PATH = os.path.join(BOT_DIR, "mainline.json")


def load_shift_config(path: str | None = None) -> dict[str, Any]:
    """Load shift_schedule.json with safe fallback to defaults."""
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
                for k, v in times.items():
                    if k in VALID_SHIFTS and isinstance(v, str) and ":" in v:
                        merged_times[k] = v.strip()
                config["push_time_by_shift"] = merged_times
            default_shift = raw.get("default_shift")
            if isinstance(default_shift, str) and default_shift.strip().lower() in VALID_SHIFTS:
                config["default_shift"] = default_shift.strip().lower()
            dates = raw.get("dates")
            if isinstance(dates, dict):
                config["dates"] = {
                    str(k).strip(): str(v).strip().lower()
                    for k, v in dates.items()
                    if str(v).strip().lower() in VALID_SHIFTS
                }
    except Exception as e:
        logger.warning(f"Failed to load shift schedule from {target}, using defaults: {e}")
    return config


def load_mainline(path: str | None = None) -> dict[str, str] | None:
    """Load mainline.json ({title, url}). Returns None if missing, empty, or invalid."""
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
        if not title and not url:
            return None
        return {"title": title, "url": url}
    except Exception as e:
        logger.warning(f"Failed to load mainline config from {target}: {e}")
        return None


def resolve_shift_for_date(
    date_str: str,
    store: HabitStore,
    config: dict[str, Any] | None = None,
) -> str:
    """Resolve shift for date_str. Priority: shift_overrides > dates config > default_shift."""
    override = store.get_shift_override(date_str)
    if override in VALID_SHIFTS:
        return override

    cfg = config if config is not None else load_shift_config()
    date_shift = (cfg.get("dates") or {}).get(date_str)
    if date_shift in VALID_SHIFTS:
        return date_shift

    default_shift = cfg.get("default_shift", DEFAULT_SHIFT)
    return default_shift if default_shift in VALID_SHIFTS else DEFAULT_SHIFT


def get_push_time_str(shift_type: str, config: dict[str, Any] | None = None) -> str:
    """Get HH:MM push time for the given shift type."""
    cfg = config if config is not None else load_shift_config()
    times = cfg.get("push_time_by_shift") or DEFAULT_PUSH_TIME_BY_SHIFT
    return times.get(shift_type, DEFAULT_PUSH_TIME_BY_SHIFT.get(shift_type, "10:00"))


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
    - already_pushed: push_log already has today's entry
    - before_target: current time < target push time
    - window_expired: current time > target push time + window_hours (skip whole day, no catch-up)
    - ready: within [target, target + window_hours]
    """
    current = now.astimezone(SG_TZ) if now is not None else now_sg()
    date_str = current.strftime("%Y-%m-%d")
    cfg = config if config is not None else load_shift_config()
    shift_type = resolve_shift_for_date(date_str, store, cfg)

    if store.has_pushed_today(date_str):
        return False, shift_type, "already_pushed"

    time_str = get_push_time_str(shift_type, cfg)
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
) -> str:
    """Build the v2 single daily habit card message (content-first, no task-name nagging)."""
    label = SHIFT_LABELS.get(shift_type, SHIFT_LABELS[DEFAULT_SHIFT])
    if mainline and (mainline.get("title") or mainline.get("url")):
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

    return "\n".join(lines)
