"""Shift-aware single daily push scheduler and mainline content loader."""

from __future__ import annotations

import datetime
import json
import logging
import os
from typing import Any

from habit_store import (
    ALTERNATE_WEEKDAYS,
    BOT_DIR,
    DEFAULT_SHIFT_MODE,
    SG_TZ,
    VALID_SHIFT_MODES,
    HabitStore,
    now_sg,
)

logger = logging.getLogger(__name__)

VALID_SHIFTS = ("early", "late", "rest")
FIXED_SHIFT = "fixed"

# Backward compatibility for legacy configs/DB rows that still contain "night"
SHIFT_ALIASES: dict[str, str] = {
    "night": "late",
}

SHIFT_LABELS: dict[str, str] = {
    "early": "早班版",
    "late": "晚班版",
    "rest": "休息版",
    "fixed": "工作日版",
}

SHIFT_MODE_LABELS: dict[str, str] = {
    "rotating": "轮班模式",
    "fixed": "固定班制",
}

DEFAULT_PUSH_TIME_BY_SHIFT: dict[str, str] = {
    "early": "06:30",
    "late": "16:00",
    "rest": "10:00",
}
DEFAULT_FIXED_PUSH_TIME = "07:30"

DEFAULT_SHIFT = "rest"
DEFAULT_SHIFT_CYCLE: dict[str, Any] = {
    "anchor_date": "2027-01-01",
    "cycle_days": 28,
    "early_days": (1, 2, 3, 6, 7),
    "late_days": (11, 12, 15, 16, 17, 20, 21),
}
DEFAULT_SCHEDULE_PATH = os.path.join(BOT_DIR, "shift_schedule.json")
DEFAULT_MAINLINE_PATH = os.path.join(BOT_DIR, "mainline.json")


def _validate_hhmm(raw: str | None) -> str | None:
    """Validate HH:MM string (00:00..23:59) and return normalized HH:MM or None."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if ":" not in cleaned:
        return None
    parts = cleaned.split(":")
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return None


def get_fixed_push_time(config: dict[str, Any] | None = None) -> str:
    """Resolve fixed-mode weekday push time: env FIXED_PUSH_TIME > config['fixed_push_time'] > '07:30'."""
    env_val = _validate_hhmm(os.getenv("FIXED_PUSH_TIME", ""))
    if env_val:
        return env_val
    if config is not None:
        cfg_val = _validate_hhmm(config.get("fixed_push_time"))
        if cfg_val:
            return cfg_val
    return DEFAULT_FIXED_PUSH_TIME


def get_base_push_times(config: dict[str, Any] | None = None) -> dict[str, str]:
    """Return base push times for all shift types including fixed-mode weekday ('fixed')."""
    cfg = config if config is not None else load_shift_config()
    times = dict(DEFAULT_PUSH_TIME_BY_SHIFT)
    raw_times = cfg.get("push_time_by_shift")
    if isinstance(raw_times, dict):
        for k in VALID_SHIFTS:
            valid = _validate_hhmm(raw_times.get(k))
            if valid:
                times[k] = valid
    times[FIXED_SHIFT] = get_fixed_push_time(cfg)
    return times


def normalize_shift(shift_type: str | None, allow_fixed: bool = False) -> str | None:
    """Normalize shift type, mapping legacy 'night' alias to 'late'."""
    if not isinstance(shift_type, str):
        return None
    cleaned = shift_type.strip().lower()
    if cleaned in VALID_SHIFTS:
        return cleaned
    if allow_fixed and cleaned == FIXED_SHIFT:
        return FIXED_SHIFT
    return SHIFT_ALIASES.get(cleaned)


def _parse_shift_cycle(raw_cycle: Any) -> dict[str, Any] | None:
    """Validate and normalize a repeating shift cycle configuration."""
    if not isinstance(raw_cycle, dict):
        return None
    raw_anchor = raw_cycle.get("anchor_date")
    if not isinstance(raw_anchor, str):
        return None
    try:
        anchor_str = datetime.date.fromisoformat(raw_anchor.strip()).isoformat()
    except ValueError:
        return None

    raw_days = raw_cycle.get("cycle_days", 28)
    try:
        cycle_days = int(raw_days)
    except (TypeError, ValueError):
        return None
    if cycle_days <= 0:
        return None

    def _parse_day_list(val: Any) -> tuple[int, ...]:
        if not isinstance(val, (list, tuple, set)):
            return ()
        days: list[int] = []
        for item in val:
            if isinstance(item, bool):
                continue
            try:
                day_num = int(item)
            except (TypeError, ValueError):
                continue
            if 1 <= day_num <= cycle_days and day_num not in days:
                days.append(day_num)
        return tuple(sorted(days))

    early_days = _parse_day_list(raw_cycle.get("early_days"))
    late_days = _parse_day_list(raw_cycle.get("late_days"))
    return {
        "anchor_date": anchor_str,
        "cycle_days": cycle_days,
        "early_days": early_days,
        "late_days": late_days,
    }


def resolve_cycle_shift(date_str: str, cycle: dict[str, Any] | None) -> str | None:
    """Resolve shift from a repeating cycle anchored at cycle['anchor_date'].

    Returns None when cycle is unset/invalid or date_str is before anchor_date.
    """
    parsed = _parse_shift_cycle(cycle)
    if not parsed:
        return None
    try:
        target = datetime.date.fromisoformat(date_str)
        anchor = datetime.date.fromisoformat(parsed["anchor_date"])
    except ValueError:
        return None
    if target < anchor:
        return None
    day_in_cycle = ((target - anchor).days % parsed["cycle_days"]) + 1
    if day_in_cycle in parsed["early_days"]:
        return "early"
    if day_in_cycle in parsed["late_days"]:
        return "late"
    return "rest"


def load_shift_config(path: str | None = None) -> dict[str, Any]:
    """Load shift_schedule.json with safe fallback to defaults and 'night' -> 'late' compatibility."""
    target = path or DEFAULT_SCHEDULE_PATH
    config: dict[str, Any] = {
        "push_time_by_shift": dict(DEFAULT_PUSH_TIME_BY_SHIFT),
        "default_shift": DEFAULT_SHIFT,
        "cycle": dict(DEFAULT_SHIFT_CYCLE),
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
            if "cycle" in raw:
                if raw["cycle"] is None:
                    config["cycle"] = None
                else:
                    parsed_cycle = _parse_shift_cycle(raw["cycle"])
                    if parsed_cycle:
                        config["cycle"] = parsed_cycle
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
    """Resolve shift for date_str.

    Priority (both modes):
    1. Same-day manual override in shift_overrides (/shift early|late|rest) — expires next day.
    2. If shift_mode == 'fixed': Sat/Sun -> 'rest', Mon..Fri -> 'fixed'.
    3. If shift_mode == 'rotating': dates config > repeating cycle > default_shift.
    """
    override = normalize_shift(store.get_shift_override(date_str), allow_fixed=True)
    if override:
        return override

    mode = store.get_shift_mode()
    if mode == "fixed":
        d = datetime.date.fromisoformat(date_str)
        return "rest" if d.weekday() >= 5 else FIXED_SHIFT

    cfg = config if config is not None else load_shift_config()
    date_shift = normalize_shift((cfg.get("dates") or {}).get(date_str))
    if date_shift:
        return date_shift

    cycle_shift = resolve_cycle_shift(date_str, cfg.get("cycle"))
    if cycle_shift:
        return cycle_shift

    default_shift = normalize_shift(cfg.get("default_shift", DEFAULT_SHIFT))
    return default_shift or DEFAULT_SHIFT


def get_push_time_str(
    shift_type: str,
    config: dict[str, Any] | None = None,
    store: HabitStore | None = None,
    shift_mode: str | None = None,
) -> str:
    """Get HH:MM push time for the given shift type (applying any per-mode auto-tuned adjustment in habit.db)."""
    norm = normalize_shift(shift_type, allow_fixed=True) or DEFAULT_SHIFT
    mode = (
        shift_mode
        if shift_mode in VALID_SHIFT_MODES
        else (store.get_shift_mode() if store is not None else DEFAULT_SHIFT_MODE)
    )
    if store is not None:
        adj = store.get_shift_time_adjustments(shift_mode=mode).get(norm)
        if adj and adj.get("adjusted_time"):
            return adj["adjusted_time"]
    if norm == FIXED_SHIFT:
        return get_fixed_push_time(config)
    cfg = config if config is not None else load_shift_config()
    times = cfg.get("push_time_by_shift") or DEFAULT_PUSH_TIME_BY_SHIFT
    return times.get(norm, DEFAULT_PUSH_TIME_BY_SHIFT.get(norm, "10:00"))


def get_next_push_info(
    store: HabitStore,
    now: datetime.datetime | None = None,
    config: dict[str, Any] | None = None,
    window_hours: int = 4,
) -> dict[str, Any]:
    """Compute current shift mode and next scheduled push (date, shift_type, HH:MM, status)."""
    current = now.astimezone(SG_TZ) if now is not None else now_sg()
    today_str = current.strftime("%Y-%m-%d")
    cfg = config if config is not None else load_shift_config()
    mode = store.get_shift_mode()
    cadence = store.get_cadence_state()
    cadence_mode = cadence["mode"]
    today_pushed = store.has_pushed_today(today_str)

    if cadence_mode == "paused":
        return {
            "mode": mode,
            "cadence_mode": cadence_mode,
            "today_pushed": today_pushed,
            "next_date": None,
            "next_shift": None,
            "next_time": None,
            "status": "paused",
        }

    # Check today first
    should_send, today_shift, reason = should_send_daily_push(
        store, now=current, config=cfg, window_hours=window_hours
    )
    today_time = get_push_time_str(today_shift, cfg, store=store, shift_mode=mode)
    if should_send:
        return {
            "mode": mode,
            "cadence_mode": cadence_mode,
            "today_pushed": False,
            "next_date": today_str,
            "next_shift": today_shift,
            "next_time": today_time,
            "status": "ready_now",
        }
    if reason == "before_target":
        return {
            "mode": mode,
            "cadence_mode": cadence_mode,
            "today_pushed": False,
            "next_date": today_str,
            "next_shift": today_shift,
            "next_time": today_time,
            "status": "scheduled_today",
        }

    # Otherwise find the next eligible future date (1..7 days ahead)
    for offset in range(1, 8):
        d = current.date() + datetime.timedelta(days=offset)
        if cadence_mode == "alternate" and d.weekday() not in ALTERNATE_WEEKDAYS:
            continue
        ds = d.strftime("%Y-%m-%d")
        st = resolve_shift_for_date(ds, store, cfg)
        tm = get_push_time_str(st, cfg, store=store, shift_mode=mode)
        return {
            "mode": mode,
            "cadence_mode": cadence_mode,
            "today_pushed": today_pushed,
            "next_date": ds,
            "next_shift": st,
            "next_time": tm,
            "status": "scheduled_future",
        }

    return {
        "mode": mode,
        "cadence_mode": cadence_mode,
        "today_pushed": today_pushed,
        "next_date": None,
        "next_shift": None,
        "next_time": None,
        "status": "paused",
    }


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
    norm_shift = normalize_shift(shift_type, allow_fixed=True) or DEFAULT_SHIFT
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
