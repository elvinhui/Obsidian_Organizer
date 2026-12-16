import datetime
import json
import os
import sys

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ, HabitStore
from shift_schedule import (
    DEFAULT_PUSH_TIME_BY_SHIFT,
    VALID_SHIFTS,
    build_daily_card_text,
    is_mainline_stale,
    load_mainline,
    load_shift_config,
    normalize_shift,
    resolve_shift_for_date,
    save_mainline,
    should_send_daily_push,
    touch_mainline,
)


def test_valid_shifts_and_default_times():
    assert VALID_SHIFTS == ("early", "late", "rest")
    assert "night" not in VALID_SHIFTS
    assert DEFAULT_PUSH_TIME_BY_SHIFT == {
        "early": "06:30",
        "late": "16:00",
        "rest": "10:00",
    }
    assert normalize_shift("night") == "late"
    assert normalize_shift("early") == "early"
    assert normalize_shift("unknown") is None


def test_shift_priority_override_gt_dates_gt_default_and_night_alias(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "06:30", "late": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {"2026-12-16": "late", "2026-12-18": "night"},
    }

    # Unlisted date -> default_shift
    assert resolve_shift_for_date("2026-12-17", store, cfg) == "rest"
    # Listed date -> dates config
    assert resolve_shift_for_date("2026-12-16", store, cfg) == "late"
    # Legacy "night" in dates config -> mapped to "late"
    assert resolve_shift_for_date("2026-12-18", store, cfg) == "late"
    # Legacy "night" in DB shift_overrides -> mapped to "late" without error
    store.set_shift_override("2026-12-17", "night")
    assert resolve_shift_for_date("2026-12-17", store, cfg) == "late"
    # Override via /shift -> wins over dates config
    store.set_shift_override("2026-12-16", "early")
    assert resolve_shift_for_date("2026-12-16", store, cfg) == "early"


def test_push_window_and_dedup_and_4h_cutoff(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "06:30", "late": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {"2026-12-16": "early"},
    }

    # Before 06:30 -> do not send (never early)
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 6, 29, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (False, "early", "before_target")

    # At 06:30 -> ready
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 6, 30, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (True, "early", "ready")

    # At 10:30 (exactly 4h after 06:30) -> still within window
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 10, 30, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (True, "early", "ready")

    # At 10:31 (> 4h after 06:30) -> window expired, do not catch up
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 10, 31, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (False, "early", "window_expired")

    # Once recorded in push_log -> never send again that day
    store.record_push_sent("2026-12-16", "early")
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 6, 45, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (False, "early", "already_pushed")


def test_cadence_alternate_and_paused_gating(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "06:30", "late": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {},
    }
    store.set_cadence_mode("alternate")

    # 2026-12-15 is Tuesday (weekday=1) -> skipped in alternate mode
    ok, _, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 15, 10, 0, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, reason) == (False, "cadence_alternate_skip")

    # 2026-12-16 is Wednesday (weekday=2) -> allowed in alternate mode
    ok, _, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 10, 0, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, reason) == (True, "ready")

    # Paused mode -> never sends
    store.set_cadence_mode("paused")
    ok, _, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 10, 0, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, reason) == (False, "cadence_paused")


def test_shift_override_recomputes_push_time_before_sent(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "06:30", "late": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {"2026-12-16": "late"},
    }
    now = datetime.datetime(2026, 12, 16, 10, 30, tzinfo=SG_TZ)
    # Late shift target is 16:00 -> before_target
    assert should_send_daily_push(store, now=now, config=cfg)[0] is False
    # User runs /shift rest -> target becomes 10:00 -> now ready
    store.set_shift_override("2026-12-16", "rest")
    ok, shift, reason = should_send_daily_push(store, now=now, config=cfg)
    assert (ok, shift, reason) == (True, "rest", "ready")


def test_mainline_load_and_fallback_and_reduced_notice(tmp_path):
    missing = str(tmp_path / "missing.json")
    assert load_mainline(missing) is None

    empty_file = tmp_path / "empty.json"
    empty_file.write_text("{}", encoding="utf-8")
    assert load_mainline(str(empty_file)) is None

    valid_file = tmp_path / "mainline.json"
    valid_file.write_text(
        json.dumps({"title": "CCNA 第 3 课", "url": "https://example.com/3"}),
        encoding="utf-8",
    )
    ml = load_mainline(str(valid_file))
    assert ml == {"title": "CCNA 第 3 课", "url": "https://example.com/3", "updated_at": ""}

    card_with_ml = build_daily_card_text("late", ml, reduced_notice=True)
    assert "🌅 今天就两件小事（晚班版）" in card_with_ml
    assert "1. 主线 5 分钟：CCNA 第 3 课 https://example.com/3" in card_with_ml
    assert "2. 停顿 2 分钟：放下手机，看窗外" in card_with_ml
    assert "/daily" in card_with_ml and "/pause" in card_with_ml

    card_fallback = build_daily_card_text("rest", None)
    assert "🌅 今天就两件小事（休息版）" in card_fallback
    assert "1. 主线 5 分钟：打开你正在学的那一节" in card_fallback


def test_load_shift_config_missing_and_legacy_night_file(tmp_path):
    cfg = load_shift_config(str(tmp_path / "nonexistent.json"))
    assert cfg["default_shift"] == "rest"
    assert cfg["push_time_by_shift"] == {"early": "06:30", "late": "16:00", "rest": "10:00"}

    legacy_file = tmp_path / "legacy_shift.json"
    legacy_file.write_text(
        json.dumps(
            {
                "push_time_by_shift": {"early": "06:30", "night": "16:30", "rest": "10:00"},
                "default_shift": "night",
                "dates": {"2026-12-16": "night"},
            }
        ),
        encoding="utf-8",
    )
    loaded = load_shift_config(str(legacy_file))
    assert loaded["default_shift"] == "late"
    assert loaded["dates"]["2026-12-16"] == "late"
    assert loaded["push_time_by_shift"]["late"] == "16:30"


def test_mainline_save_touch_and_14_day_stale_fallback(tmp_path):
    ml_path = str(tmp_path / "mainline.json")
    t0 = datetime.datetime(2026, 12, 1, 10, 0, tzinfo=SG_TZ)
    saved = save_mainline("AWS SAA 第 10 节", url="https://example.com/10", now=t0, path=ml_path)
    assert saved["title"] == "AWS SAA 第 10 节"
    assert saved["updated_at"].startswith("2026-12-01")

    # Day 14 -> still fresh
    t14 = t0 + datetime.timedelta(days=14)
    assert is_mainline_stale(saved, now=t14) is False
    card_fresh = build_daily_card_text("early", saved, now=t14)
    assert "AWS SAA 第 10 节" in card_fresh

    # Day 15 (> 14 days) -> stale, falls back to generic prompt without old title
    t15 = t0 + datetime.timedelta(days=14, minutes=1)
    assert is_mainline_stale(saved, now=t15) is True
    card_stale = build_daily_card_text("early", saved, now=t15)
    assert "1. 主线 5 分钟：打开课程，继续下一节" in card_stale
    assert "AWS SAA 第 10 节" not in card_stale

    # Touching ("✅ 主线没变") refreshes updated_at -> fresh again
    touched = touch_mainline(now=t15, path=ml_path)
    assert touched is not None
    assert is_mainline_stale(touched, now=t15) is False
    assert "AWS SAA 第 10 节" in build_daily_card_text("early", touched, now=t15)
