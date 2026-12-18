import datetime
import os
import sys

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ, HabitStore
from shift_schedule import get_push_time_str, should_send_daily_push


def test_response_timing_recorded_for_done_skip_and_snooze(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))

    # Day 1: done
    t_sent1 = datetime.datetime(2026, 12, 1, 6, 30, tzinfo=SG_TZ)
    t_resp1 = datetime.datetime(2026, 12, 1, 6, 42, tzinfo=SG_TZ)
    store.record_push_sent("2026-12-01", "early", now=t_sent1)
    store.record_habit("2026-12-01", "mainline", "done", now=t_resp1)

    # Day 2: skip
    t_sent2 = datetime.datetime(2026, 12, 2, 16, 0, tzinfo=SG_TZ)
    t_resp2 = datetime.datetime(2026, 12, 2, 16, 10, tzinfo=SG_TZ)
    store.record_push_sent("2026-12-02", "late", now=t_sent2)
    store.skip_all("2026-12-02", now=t_resp2)

    # Day 3: snooze counts as response and prevents ignore marking after 4h
    t_sent3 = datetime.datetime(2026, 12, 3, 10, 0, tzinfo=SG_TZ)
    t_resp3 = datetime.datetime(2026, 12, 3, 10, 5, tzinfo=SG_TZ)
    store.record_push_sent("2026-12-03", "rest", now=t_sent3)
    assert store.request_snooze("2026-12-03", now=t_resp3) is not None

    ignored = store.mark_ignored_pushes(now=datetime.datetime(2026, 12, 3, 18, 0, tzinfo=SG_TZ))
    assert ignored == []

    stats = store.get_weekly_response_stats(datetime.date(2026, 12, 3))
    assert stats["pushed_days"] == 3
    assert stats["responded_days"] == 3
    assert stats["response_rate_pct"] == 100.0
    assert stats["by_shift"]["early"]["responded"] == 1
    assert stats["by_shift"]["late"]["responded"] == 1
    assert stats["by_shift"]["rest"]["responded"] == 1


def test_14_day_shift_time_auto_tuning_clamped_to_1_hour(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    base_times = {"early": "06:30", "late": "16:00", "rest": "10:00"}

    # Seed early shift responses: user consistently responds fastest around 07:15 (within +1h of 06:30)
    # Seed late shift responses: user responds around 18:00 (+2h -> MUST clamp to 17:00 = +1h max)
    start_day = datetime.date(2026, 12, 1)
    for i in range(4):
        d = start_day + datetime.timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        store.record_push_sent(ds, "early", now=datetime.datetime(d.year, d.month, d.day, 6, 30, tzinfo=SG_TZ))
        store.record_habit(ds, "mainline", "done", now=datetime.datetime(d.year, d.month, d.day, 7, 15, tzinfo=SG_TZ))

    for i in range(4, 8):
        d = start_day + datetime.timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        store.record_push_sent(ds, "late", now=datetime.datetime(d.year, d.month, d.day, 16, 0, tzinfo=SG_TZ))
        store.record_habit(ds, "mainline", "done", now=datetime.datetime(d.year, d.month, d.day, 18, 0, tzinfo=SG_TZ))

    # Day 13 (< 14 days) -> no adjustment yet
    early_check = store.compute_and_apply_shift_time_tuning(
        base_times, now=datetime.datetime(2026, 12, 14, 16, 0, tzinfo=SG_TZ)
    )
    assert early_check == []

    # Day 14 (>= 14 days since 2026-12-01) -> adjusts early to 07:15 and late clamped to 17:00
    changed = store.compute_and_apply_shift_time_tuning(
        base_times, now=datetime.datetime(2026, 12, 15, 16, 0, tzinfo=SG_TZ)
    )
    changed_map = {c["shift_type"]: c["adjusted_time"] for c in changed}
    assert changed_map["early"] == "07:15"
    assert changed_map["late"] == "17:00"  # Strictly clamped to 16:00 + 1h

    # Weekly announcement tracking
    unannounced = store.get_unannounced_time_adjustments()
    assert len(unannounced) == 2
    store.mark_time_adjustments_announced()
    assert store.get_unannounced_time_adjustments() == []

    # shift_schedule uses tuned time automatically
    cfg = {"push_time_by_shift": base_times, "default_shift": "early", "dates": {}}
    assert get_push_time_str("early", cfg, store=store) == "07:15"
    # At 06:45 (after original 06:30, before tuned 07:15) -> waits until 07:15
    ok, _, reason = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 6, 45, tzinfo=SG_TZ), config=cfg
    )
    assert (ok, reason) == (False, "before_target")
    ok2, _, reason2 = should_send_daily_push(
        store, now=datetime.datetime(2026, 12, 16, 7, 15, tzinfo=SG_TZ), config=cfg
    )
    assert (ok2, reason2) == (True, "ready")


def test_weekly_feedback_rules_and_persistence(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    base_times = {"early": "06:30", "late": "16:00", "rest": "10:00"}
    now = datetime.datetime(2026, 12, 20, 16, 0, tzinfo=SG_TZ)

    # Seed one ignored early push so bad_time targets 'early'
    store.record_push_sent("2026-12-18", "early", now=datetime.datetime(2026, 12, 18, 6, 30, tzinfo=SG_TZ))

    # 1. bad_time -> shifts early by +30m (06:30 -> 07:00)
    res1 = store.apply_weekly_feedback("2026-W51", "bad_time", base_times, now=now)
    assert res1["action"] == "shift_time"
    assert res1["shift_type"] == "early"
    assert res1["new_time"] == "07:00"
    assert store.get_weekly_feedback("2026-W51")["reason"] == "bad_time"

    # 2. too_tired -> downgrades cadence to alternate
    res2 = store.apply_weekly_feedback("2026-W52", "too_tired", base_times, now=now)
    assert res2["action"] == "reduce_cadence"
    assert store.get_cadence_state()["mode"] == "alternate"

    # 3. forgot -> keeps current cadence (never adds pushes)
    store.set_cadence_mode("daily", now=now)
    res3 = store.apply_weekly_feedback("2027-W01", "forgot", base_times, now=now)
    assert res3["action"] == "keep"
    assert store.get_cadence_state()["mode"] == "daily"

    # 4. useless_content -> downgrades cadence to alternate
    res4 = store.apply_weekly_feedback("2027-W02", "useless_content", base_times, now=now)
    assert res4["action"] == "reduce_cadence"
    assert store.get_cadence_state()["mode"] == "alternate"


def test_shift_time_tuning_isolated_between_rotating_and_fixed_modes(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    base_times = {"early": "06:30", "late": "16:00", "rest": "10:00", "fixed": "07:30"}

    # Seed rotating mode 'rest' responses around 10:45 starting 2026-12-01
    store.set_shift_mode("rotating")
    for i in range(4):
        d = datetime.date(2026, 12, 1) + datetime.timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        store.record_push_sent(ds, "rest", now=datetime.datetime(d.year, d.month, d.day, 10, 0, tzinfo=SG_TZ))
        store.record_habit(ds, "mainline", "done", now=datetime.datetime(d.year, d.month, d.day, 10, 45, tzinfo=SG_TZ))

    # Tune rotating mode on day 14 -> rotating 'rest' becomes 10:45
    changed_rot = store.compute_and_apply_shift_time_tuning(
        base_times, now=datetime.datetime(2026, 12, 15, 16, 0, tzinfo=SG_TZ), shift_mode="rotating"
    )
    assert {c["shift_type"]: c["adjusted_time"] for c in changed_rot} == {"rest": "10:45"}

    # Switch to fixed mode -> rotating tuning MUST NOT pollute fixed mode's 'rest' or 'fixed'
    store.set_shift_mode("fixed")
    assert store.get_shift_time_adjustments(shift_mode="fixed") == {}
    assert get_push_time_str("rest", store=store) == "10:00"
    assert get_push_time_str("fixed", store=store) == "07:30"

    # Fixed mode has no 14-day history yet -> tuning returns []
    changed_fix_early = store.compute_and_apply_shift_time_tuning(
        base_times, now=datetime.datetime(2026, 12, 15, 16, 0, tzinfo=SG_TZ), shift_mode="fixed"
    )
    assert changed_fix_early == []

    # Switch back to rotating -> rotating 'rest' adjustment 10:45 is preserved intact
    store.set_shift_mode("rotating")
    assert get_push_time_str("rest", store=store) == "10:45"


def test_legacy_shift_time_adjustments_migration(tmp_path):
    import sqlite3

    db_path = str(tmp_path / "legacy_habit.db")
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE push_log (
                date TEXT PRIMARY KEY,
                shift_type TEXT NOT NULL,
                sent_at TEXT NOT NULL
            );
            CREATE TABLE shift_time_adjustments (
                shift_type TEXT PRIMARY KEY,
                adjusted_time TEXT NOT NULL,
                base_time TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                announced_in_weekly INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO shift_time_adjustments
            VALUES ('early', '07:00', '06:30', 'legacy', '2026-12-01T00:00:00+08:00', 1);
            """
        )

    store = HabitStore(db_path)
    rot_adj = store.get_shift_time_adjustments(shift_mode="rotating")
    assert rot_adj["early"]["adjusted_time"] == "07:00"
    assert store.get_shift_time_adjustments(shift_mode="fixed") == {}
