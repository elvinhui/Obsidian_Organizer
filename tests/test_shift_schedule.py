import datetime
import json
import os
import sys

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ, HabitStore
from shift_schedule import (
    build_daily_card_text,
    load_mainline,
    load_shift_config,
    resolve_shift_for_date,
    should_send_daily_push,
)


def test_shift_priority_override_gt_dates_gt_default(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "15:30", "late": "10:00", "night": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {"2026-12-16": "night"},
    }

    # Unlisted date -> default_shift
    assert resolve_shift_for_date("2026-12-17", store, cfg) == "rest"
    # Listed date -> dates config
    assert resolve_shift_for_date("2026-12-16", store, cfg) == "night"
    # Override via /shift -> wins over dates config
    store.set_shift_override("2026-12-16", "early")
    assert resolve_shift_for_date("2026-12-16", store, cfg) == "early"


def test_push_window_and_dedup_and_4h_cutoff(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "15:30", "late": "10:00", "night": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {"2026-12-16": "night"},
    }

    # Before 16:00 -> do not send
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 15, 59, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (False, "night", "before_target")

    # At 16:00 -> ready
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 16, 0, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (True, "night", "ready")

    # At 20:00 (exactly 4h after 16:00) -> still within window
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 20, 0, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (True, "night", "ready")

    # At 20:01 (> 4h after 16:00) -> window expired, do not catch up
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 20, 1, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (False, "night", "window_expired")

    # Once recorded in push_log -> never send again that day
    store.record_push_sent("2026-12-16", "night")
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 16, 15, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (False, "night", "already_pushed")


def test_shift_override_recomputes_push_time_before_sent(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "15:30", "late": "10:00", "night": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {"2026-12-16": "night"},
    }
    now = datetime.datetime(2026, 12, 16, 10, 30, tzinfo=SG_TZ)
    # Night shift target is 16:00 -> before_target
    assert should_send_daily_push(store, now=now, config=cfg)[0] is False
    # User runs /shift late -> target becomes 10:00 -> now ready
    store.set_shift_override("2026-12-16", "late")
    ok, shift, reason = should_send_daily_push(store, now=now, config=cfg)
    assert (ok, shift, reason) == (True, "late", "ready")


def test_mainline_load_and_fallback(tmp_path):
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
    assert ml == {"title": "CCNA 第 3 课", "url": "https://example.com/3"}

    card_with_ml = build_daily_card_text("night", ml)
    assert "🌅 今天就两件小事（夜班版）" in card_with_ml
    assert "1. 主线 5 分钟：CCNA 第 3 课 https://example.com/3" in card_with_ml
    assert "2. 停顿 2 分钟：放下手机，看窗外" in card_with_ml

    card_fallback = build_daily_card_text("rest", None)
    assert "🌅 今天就两件小事（休息版）" in card_fallback
    assert "1. 主线 5 分钟：打开你正在学的那一节" in card_fallback


def test_load_shift_config_missing_falls_back_to_defaults(tmp_path):
    cfg = load_shift_config(str(tmp_path / "nonexistent.json"))
    assert cfg["default_shift"] == "rest"
    assert cfg["push_time_by_shift"]["night"] == "16:00"
