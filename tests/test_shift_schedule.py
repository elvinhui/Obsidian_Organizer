import datetime
import json
import os
import sys

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ, HabitStore
from shift_schedule import (
    DEFAULT_FIXED_PUSH_TIME,
    DEFAULT_PUSH_TIME_BY_SHIFT,
    DEFAULT_SHIFT_CYCLE,
    VALID_SHIFTS,
    build_daily_card_text,
    get_fixed_push_time,
    get_next_push_info,
    get_push_time_str,
    is_mainline_stale,
    load_mainline,
    load_shift_config,
    normalize_shift,
    resolve_cycle_shift,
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


def test_fixed_mode_weekdays_and_weekend_rest_and_env_time(tmp_path, monkeypatch):
    monkeypatch.delenv("FIXED_PUSH_TIME", raising=False)
    db_path = str(tmp_path / "habit.db")
    store = HabitStore(db_path)
    assert store.get_shift_mode() == "rotating"

    store.set_shift_mode("fixed")
    # Persisted across restart (new HabitStore instance)
    store_reloaded = HabitStore(db_path)
    assert store_reloaded.get_shift_mode() == "fixed"

    # 2026-12-18 is Friday (weekday=4) -> fixed, default 07:30
    assert resolve_shift_for_date("2026-12-18", store_reloaded) == "fixed"
    assert get_fixed_push_time() == DEFAULT_FIXED_PUSH_TIME == "07:30"
    assert get_push_time_str("fixed", store=store_reloaded) == "07:30"

    ok_before, shift_b, reason_b = should_send_daily_push(
        store_reloaded, now=datetime.datetime(2026, 12, 18, 7, 29, tzinfo=SG_TZ)
    )
    assert (ok_before, shift_b, reason_b) == (False, "fixed", "before_target")

    ok_at, shift_a, reason_a = should_send_daily_push(
        store_reloaded, now=datetime.datetime(2026, 12, 18, 7, 30, tzinfo=SG_TZ)
    )
    assert (ok_at, shift_a, reason_a) == (True, "fixed", "ready")

    # Custom FIXED_PUSH_TIME env var
    monkeypatch.setenv("FIXED_PUSH_TIME", "08:15")
    assert get_fixed_push_time() == "08:15"
    assert get_push_time_str("fixed", store=store_reloaded) == "08:15"

    # 2026-12-19 Saturday (weekday=5) & 2026-12-20 Sunday (weekday=6) -> rest at 10:00
    assert resolve_shift_for_date("2026-12-19", store_reloaded) == "rest"
    assert resolve_shift_for_date("2026-12-20", store_reloaded) == "rest"
    ok_sat_early, shift_s1, reason_s1 = should_send_daily_push(
        store_reloaded, now=datetime.datetime(2026, 12, 19, 8, 30, tzinfo=SG_TZ)
    )
    assert (ok_sat_early, shift_s1, reason_s1) == (False, "rest", "before_target")
    ok_sat_at, shift_s2, reason_s2 = should_send_daily_push(
        store_reloaded, now=datetime.datetime(2026, 12, 19, 10, 0, tzinfo=SG_TZ)
    )
    assert (ok_sat_at, shift_s2, reason_s2) == (True, "rest", "ready")


def test_switch_mode_same_day_no_duplicate_push_and_unpushed_uses_new_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("FIXED_PUSH_TIME", raising=False)
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "06:30", "late": "16:00", "rest": "10:00"},
        "default_shift": "rest",
        "dates": {"2026-12-18": "early", "2026-12-21": "late"},
    }

    # Case A: Already pushed today under rotating (early 06:30) -> switch to fixed -> NO duplicate push
    store.record_push_sent("2026-12-18", "early", now=datetime.datetime(2026, 12, 18, 6, 30, tzinfo=SG_TZ))
    store.set_shift_mode("fixed")
    ok, shift, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 18, 7, 30, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, shift, reason) == (False, "fixed", "already_pushed")
    info = get_next_push_info(store, now=datetime.datetime(2026, 12, 18, 7, 30, tzinfo=SG_TZ), config=cfg)
    assert info["today_pushed"] is True
    assert info["next_date"] == "2026-12-19"
    assert info["next_shift"] == "rest"
    assert info["next_time"] == "10:00"

    # Case B: Not pushed yet on Monday 2026-12-21 -> starts in rotating (late 16:00), switch to fixed at 07:45 -> ready immediately
    store.set_shift_mode("rotating")
    now_mon = datetime.datetime(2026, 12, 21, 7, 45, tzinfo=SG_TZ)
    assert should_send_daily_push(store, now=now_mon, config=cfg) == (False, "late", "before_target")
    store.set_shift_mode("fixed")
    assert should_send_daily_push(store, now=now_mon, config=cfg) == (True, "fixed", "ready")


def test_manual_override_priority_in_both_modes_and_expires_next_day(tmp_path, monkeypatch):
    monkeypatch.delenv("FIXED_PUSH_TIME", raising=False)
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = {
        "push_time_by_shift": {"early": "06:30", "late": "16:00", "rest": "10:00"},
        "default_shift": "early",
        "dates": {"2026-12-23": "early", "2026-12-24": "early"},
    }

    # Fixed mode: 2026-12-23 (Wed holiday) overridden with /shift rest -> rest today, fixed tomorrow (2026-12-24 Thu)
    store.set_shift_mode("fixed")
    store.set_shift_override("2026-12-23", "rest")
    assert resolve_shift_for_date("2026-12-23", store, cfg) == "rest"
    assert should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 23, 8, 0, tzinfo=SG_TZ), config=cfg
    ) == (False, "rest", "before_target")
    assert should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 23, 10, 0, tzinfo=SG_TZ), config=cfg
    ) == (True, "rest", "ready")
    # Next day (2026-12-24 Thu): override expired -> back to fixed 07:30
    assert resolve_shift_for_date("2026-12-24", store, cfg) == "fixed"
    assert should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 24, 7, 30, tzinfo=SG_TZ), config=cfg
    ) == (True, "fixed", "ready")

    # Rotating mode: same override priority and next-day expiration
    store.set_shift_mode("rotating")
    assert resolve_shift_for_date("2026-12-23", store, cfg) == "rest"
    assert resolve_shift_for_date("2026-12-24", store, cfg) == "early"


def test_switch_mode_preserves_anti_ignore_cadence_state(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    store.set_cadence_mode("alternate")
    store.set_shift_mode("fixed")
    assert store.get_cadence_state()["mode"] == "alternate"

    store.set_cadence_mode("paused")
    store.set_shift_mode("rotating")
    assert store.get_cadence_state()["mode"] == "paused"
    info = get_next_push_info(store, now=datetime.datetime(2026, 12, 18, 9, 0, tzinfo=SG_TZ))
    assert info["status"] == "paused"
    assert info["next_date"] is None


def test_28_day_repeating_shift_cycle_and_pre_anchor_rest(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    # Default config loaded when shift_schedule.json does not exist uses DEFAULT_SHIFT_CYCLE
    cfg = load_shift_config(str(tmp_path / "missing_schedule.json"))
    assert cfg["cycle"] == DEFAULT_SHIFT_CYCLE

    # Pre-anchor dates (before 2027-01-01) -> rest
    assert resolve_cycle_shift("2026-12-30", cfg["cycle"]) is None
    assert resolve_cycle_shift("2026-12-31", cfg["cycle"]) is None
    assert resolve_shift_for_date("2026-12-30", store, cfg) == "rest"
    assert resolve_shift_for_date("2026-12-31", store, cfg) == "rest"

    # Key dates in first cycle and start of second cycle
    assert resolve_shift_for_date("2027-01-01", store, cfg) == "early"
    assert resolve_shift_for_date("2027-01-04", store, cfg) == "rest"
    assert resolve_shift_for_date("2027-01-11", store, cfg) == "late"
    assert resolve_shift_for_date("2027-01-29", store, cfg) == "early"

    # Exhaustive check across full 28-day cycle (2027-01-01 .. 2027-01-28) + next cycle start
    expected_early = {1, 2, 3, 6, 7}
    expected_late = {11, 12, 15, 16, 17, 20, 21}
    anchor = datetime.date(2027, 1, 1)
    for offset in range(35):
        d = anchor + datetime.timedelta(days=offset)
        day_num = (offset % 28) + 1
        expected = "early" if day_num in expected_early else ("late" if day_num in expected_late else "rest")
        assert resolve_shift_for_date(d.isoformat(), store, cfg) == expected, f"Mismatch on {d} (day {day_num})"

    # Push times unchanged: early 06:30, late 16:00, rest 10:00
    assert get_push_time_str("early", cfg, store=store) == "06:30"
    assert get_push_time_str("late", cfg, store=store) == "16:00"
    assert get_push_time_str("rest", cfg, store=store) == "10:00"

    # Priority: /shift override > dates > cycle
    store.set_shift_override("2027-01-01", "rest")
    assert resolve_shift_for_date("2027-01-01", store, cfg) == "rest"
    assert resolve_shift_for_date("2027-01-02", store, cfg) == "early"


def test_next_push_info_transition_into_2027_cycle(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    cfg = load_shift_config(str(tmp_path / "missing_schedule.json"))

    # On 2026-12-30 after 10:00 push sent -> next is 2026-12-31 rest 10:00
    store.record_push_sent("2026-12-30", "rest", now=datetime.datetime(2026, 12, 30, 10, 5, tzinfo=SG_TZ))
    info_dec30 = get_next_push_info(store, now=datetime.datetime(2026, 12, 30, 10, 35, tzinfo=SG_TZ), config=cfg)
    assert info_dec30["next_date"] == "2026-12-31"
    assert info_dec30["next_shift"] == "rest"
    assert info_dec30["next_time"] == "10:00"

    # On 2026-12-31 after 10:00 push sent -> next is 2027-01-01 early 06:30
    store.record_push_sent("2026-12-31", "rest", now=datetime.datetime(2026, 12, 31, 10, 5, tzinfo=SG_TZ))
    info_dec31 = get_next_push_info(store, now=datetime.datetime(2026, 12, 31, 10, 35, tzinfo=SG_TZ), config=cfg)
    assert info_dec31["next_date"] == "2027-01-01"
    assert info_dec31["next_shift"] == "early"
    assert info_dec31["next_time"] == "06:30"
