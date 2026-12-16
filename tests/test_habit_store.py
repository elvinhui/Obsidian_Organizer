import datetime
import os
import sys

import pytest

# Ensure lightsail_bot modules are importable
BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import (
    HABITS_CONFIG,
    SG_TZ,
    HabitStore,
    normalize_habit_id,
    resolve_habit_db_path,
)


def test_habits_config_has_two_v2_habits():
    assert [h["id"] for h in HABITS_CONFIG] == ["mainline", "pause"]


def test_resolve_habit_db_path_relative_uses_bot_dir(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HABIT_DB_PATH", "habit.db")
    resolved = resolve_habit_db_path()
    assert os.path.normcase(resolved) == os.path.normcase(os.path.join(BOT_DIR, "habit.db"))


def test_resolve_habit_db_path_absolute_kept(tmp_path):
    abs_path = str(tmp_path / "custom.db")
    assert resolve_habit_db_path(abs_path) == abs_path


def test_legacy_habit_id_mapping():
    assert normalize_habit_id("meditate") == "pause"
    assert normalize_habit_id("stare") == "pause"
    assert normalize_habit_id("nophone") == "pause"
    assert normalize_habit_id("read") == "mainline"
    assert normalize_habit_id("mainline") == "mainline"
    assert normalize_habit_id("pause") == "pause"
    assert normalize_habit_id("unknown") is None


def test_done_and_skipped_idempotency_and_override_rules(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    day = "2026-12-16"

    # First click skipped
    store.record_habit(day, "mainline", "skipped")
    assert store.get_day_statuses(day)["mainline"] == "skipped"

    # Done overrides skipped
    store.record_habit(day, "mainline", "done")
    assert store.get_day_statuses(day)["mainline"] == "done"

    # Duplicate done is idempotent
    store.record_habit(day, "mainline", "done")
    assert store.get_day_statuses(day)["mainline"] == "done"

    # Skipped does NOT override done
    store.record_habit(day, "mainline", "skipped")
    assert store.get_day_statuses(day)["mainline"] == "done"

    # skip_all skips pause while preserving mainline=done
    store.skip_all(day)
    statuses = store.get_day_statuses(day)
    assert statuses["mainline"] == "done"
    assert statuses["pause"] == "skipped"


def test_legacy_id_writes_to_mapped_habit(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    day = "2026-12-16"

    store.record_habit(day, "meditate", "done", source="legacy")
    store.record_habit(day, "read", "done", source="legacy")
    statuses = store.get_day_statuses(day)
    assert statuses == {"mainline": "done", "pause": "done"}


def test_push_log_dedup(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    day = "2026-12-16"

    assert store.has_pushed_today(day) is False
    assert store.record_push_sent(day, "night") is True
    assert store.has_pushed_today(day) is True
    # Second insert for same date returns False
    assert store.record_push_sent(day, "night") is False


def test_snooze_only_once_per_day_and_due_trigger(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    day = "2026-12-16"
    t0 = datetime.datetime(2026, 12, 16, 16, 0, tzinfo=SG_TZ)

    due = store.request_snooze(day, now=t0, delay_hours=2)
    assert due == datetime.datetime(2026, 12, 16, 18, 0, tzinfo=SG_TZ)
    # Second snooze request same day is rejected
    assert store.request_snooze(day, now=t0, delay_hours=2) is None

    # Before due time -> not due
    assert store.is_snooze_due(day, now=datetime.datetime(2026, 12, 16, 17, 59, tzinfo=SG_TZ)) is False
    # At due time -> due
    assert store.is_snooze_due(day, now=datetime.datetime(2026, 12, 16, 18, 0, tzinfo=SG_TZ)) is True
    # After marking sent -> no longer due
    store.mark_snooze_sent(day)
    assert store.is_snooze_due(day, now=datetime.datetime(2026, 12, 16, 18, 15, tzinfo=SG_TZ)) is False


def test_weekly_stats_and_markdown(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    # Week of 2026-12-14 (Mon) .. 2026-12-20 (Sun) -> 2026-W51
    store.record_habit("2026-12-14", "mainline", "done")
    store.record_habit("2026-12-14", "pause", "done")
    store.record_habit("2026-12-15", "mainline", "done")
    store.skip_all("2026-12-16")

    stats = store.get_week_stats(datetime.date(2026, 12, 16))
    assert stats["iso_week"] == "2026-W51"
    assert stats["done_by_habit"] == {"mainline": 2, "pause": 1}
    assert stats["days_any_done"] == 2
    assert stats["days_all_done"] == 1
    assert stats["days_responded"] == 3
    assert len(stats["days"]) == 7

    filename, md = store.render_weekly_markdown(datetime.date(2026, 12, 16))
    assert filename == "习惯周报_2026-W51.md"
    assert "2026-12-14" in md
    assert "✅ done" in md
    assert "⏭ skipped" in md


def test_anti_ignore_3_days_downgrades_to_alternate(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))

    # 3 pushes with no response
    store.record_push_sent("2026-12-14", "early", now=datetime.datetime(2026, 12, 14, 6, 30, tzinfo=SG_TZ))
    store.record_push_sent("2026-12-15", "early", now=datetime.datetime(2026, 12, 15, 6, 30, tzinfo=SG_TZ))
    store.record_push_sent("2026-12-16", "late", now=datetime.datetime(2026, 12, 16, 16, 0, tzinfo=SG_TZ))

    # Only 3h59m after 3rd push -> not yet ignored, still daily
    st = store.evaluate_cadence(now=datetime.datetime(2026, 12, 16, 19, 59, tzinfo=SG_TZ))
    assert st["mode"] == "daily"

    # At 4h after 3rd push -> 3 consecutive ignores -> alternate + reduced_notice_pending
    st = store.evaluate_cadence(now=datetime.datetime(2026, 12, 16, 20, 0, tzinfo=SG_TZ))
    assert st["mode"] == "alternate"
    assert st["reduced_notice_pending"] is True

    store.clear_reduced_notice()
    assert store.get_cadence_state()["reduced_notice_pending"] is False


def test_anti_ignore_alternate_low_response_auto_pauses(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    t0 = datetime.datetime(2026, 12, 16, 20, 0, tzinfo=SG_TZ)
    store.set_cadence_mode("alternate", now=t0, reduced_notice_pending=False)

    # Only 1 response in the next 7 days (< 2)
    store.record_habit("2026-12-18", "mainline", "done")

    # Day 6 -> still alternate
    st = store.evaluate_cadence(now=t0 + datetime.timedelta(days=6))
    assert st["mode"] == "alternate"

    # Day 7 with < 2 responses -> auto paused
    st = store.evaluate_cadence(now=t0 + datetime.timedelta(days=7))
    assert st["mode"] == "paused"

    # User runs /daily -> restored
    st = store.set_cadence_mode("daily", now=t0 + datetime.timedelta(days=8))
    assert st["mode"] == "daily"


def test_anti_ignore_response_breaks_ignore_streak(tmp_path):
    store = HabitStore(str(tmp_path / "habit.db"))
    store.record_push_sent("2026-12-14", "early", now=datetime.datetime(2026, 12, 14, 6, 30, tzinfo=SG_TZ))
    store.record_push_sent("2026-12-15", "early", now=datetime.datetime(2026, 12, 15, 6, 30, tzinfo=SG_TZ))
    store.skip_all("2026-12-15")  # Skip counts as responded!
    store.record_push_sent("2026-12-16", "late", now=datetime.datetime(2026, 12, 16, 16, 0, tzinfo=SG_TZ))

    st = store.evaluate_cadence(now=datetime.datetime(2026, 12, 16, 21, 0, tzinfo=SG_TZ))
    assert st["mode"] == "daily"
