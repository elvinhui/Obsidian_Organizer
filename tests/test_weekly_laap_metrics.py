"""Tests for Task B: weekly summary LAAP evaluation metrics line."""

from __future__ import annotations

import asyncio
import datetime
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BOT_DIR = os.path.join(REPO_ROOT, "lightsail_bot")
for p in (REPO_ROOT, BOT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_FOR_PYTEST_ONLY")
os.environ.setdefault("GEMINI_API_KEY", "test-gemini-key")

from habit_store import HabitStore, SG_TZ, format_weekly_laap_line  # noqa: E402
from screentime_store import ScreenTimeStore  # noqa: E402
import telegram_bot as tb  # noqa: E402


def test_laap_weekly_metrics_populated(tmp_path):
    """Computes all 6 LAAP metrics accurately from habit.db + screentime.db for the target ISO week."""
    hstore = HabitStore(str(tmp_path / "habit.db"))
    ststore = ScreenTimeStore(str(tmp_path / "screentime.db"))

    # Target ISO week: 2026-12-28 (Mon) .. 2027-01-03 (Sun)
    ref_date = datetime.date(2026, 12, 31)

    # 3 responded days (28, 29, 30) and 1 ignored day (31)
    for d in ("2026-12-28", "2026-12-29", "2026-12-30"):
        dt = datetime.datetime.fromisoformat(f"{d}T10:00:00+08:00")
        hstore.record_push_sent(d, "rest", now=dt)
        hstore.record_habit(d, "mainline", "done", now=dt + datetime.timedelta(minutes=15))

    dt31 = datetime.datetime(2026, 12, 31, 9, 0, tzinfo=SG_TZ)
    hstore.record_push_sent("2026-12-31", "rest", now=dt31)
    hstore.mark_ignored_pushes(now=datetime.datetime(2026, 12, 31, 15, 0, tzinfo=SG_TZ))

    # Card reads: 2 in current week, 1 in previous week (must be excluded)
    hstore.mark_card_read("卡片A", now=datetime.datetime(2026, 12, 28, 20, 0, tzinfo=SG_TZ))
    hstore.mark_card_read("卡片B", now=datetime.datetime(2026, 12, 30, 21, 0, tzinfo=SG_TZ))
    hstore.mark_card_read("旧卡片", now=datetime.datetime(2026, 12, 19, 21, 0, tzinfo=SG_TZ))

    # Open question quiz answers: 1 answered this week, 1 still 持续迭代, 1 answered last week
    with hstore._connect() as conn:
        conn.execute(
            """
            INSERT INTO oq_index (filename, filepath, source_cards, status, mtime, updated_at)
            VALUES (?, ?, '[]', ?, 1.0, ?)
            """,
            ("q1.md", "/tmp/q1.md", "已回答", "2026-12-29T18:00:00+08:00"),
        )
        conn.execute(
            """
            INSERT INTO oq_index (filename, filepath, source_cards, status, mtime, updated_at)
            VALUES (?, ?, '[]', ?, 1.0, ?)
            """,
            ("q2.md", "/tmp/q2.md", "持续迭代", "2026-12-29T18:00:00+08:00"),
        )
        conn.execute(
            """
            INSERT INTO oq_index (filename, filepath, source_cards, status, mtime, updated_at)
            VALUES (?, ?, '[]', ?, 1.0, ?)
            """,
            ("q_old.md", "/tmp/q_old.md", "已回答", "2026-12-20T18:00:00+08:00"),
        )

    # Screen time: 2 days reported in current week, 50% distraction
    ststore.upsert_daily_usage({
        "date": "2026-12-28",
        "device": "android",
        "apps": [
            {"package": "md.obsidian", "name": "Obsidian", "minutes": 60},
            {"package": "com.ss.android.ugc.aweme", "name": "抖音", "minutes": 60},
        ],
    })
    ststore.upsert_daily_usage({
        "date": "2026-12-29",
        "device": "android",
        "apps": [
            {"package": "md.obsidian", "name": "Obsidian", "minutes": 40},
            {"package": "com.ss.android.ugc.aweme", "name": "抖音", "minutes": 40},
        ],
    })

    line = format_weekly_laap_line(hstore, ststore, ref_date=ref_date)
    assert "LAAP 评估" in line
    assert "响应 3/7" in line
    assert "忽略 1天" in line
    assert "屏时上报 2/7" in line
    assert "分心 50.0%" in line
    assert "卡片已读 2" in line
    assert "出题 1/—" in line


def test_laap_weekly_metrics_empty_dbs_no_error(tmp_path):
    """Empty DBs never crash and render 0 / — without fabricating numbers."""
    hstore = HabitStore(str(tmp_path / "empty_habit.db"))
    ststore = ScreenTimeStore(str(tmp_path / "empty_st.db"))

    line = format_weekly_laap_line(hstore, ststore, ref_date=datetime.date(2026, 12, 31))
    assert line == "• LAAP 评估：响应 0/7 · 忽略 0天 · 屏时上报 0/7 · 分心 — · 卡片已读 0 · 出题 0/—"


def test_weekly_summary_job_and_preview_include_laap_line(monkeypatch, tmp_path):
    """Both weekly_summary_job and preview_weekly_summary include the LAAP evaluation line."""
    hstore = HabitStore(str(tmp_path / "habit.db"))
    ststore = ScreenTimeStore(str(tmp_path / "st.db"))
    monkeypatch.setattr(tb, "habit_store", hstore)
    monkeypatch.setattr(tb, "screentime_store", ststore)
    monkeypatch.setattr(tb, "get_registered_users", lambda: [111222])
    monkeypatch.setattr(tb, "sync_weekly_habit_report", lambda d: ("习惯周报_2026-W53.md", True))
    monkeypatch.setattr(
        tb,
        "sync_weekly_screentime_report",
        lambda d: ("屏幕时间周报_2026-W53.md", False, ststore.get_week_summary(d)),
    )
    monkeypatch.setattr(tb, "_count_weekly_pending_reviews", lambda d: 0)
    monkeypatch.setattr(tb, "load_mainline", lambda: {"title": "测试主线"})
    monkeypatch.setattr(tb, "now_sg", lambda: datetime.datetime(2026, 12, 31, 16, 0, tzinfo=SG_TZ))

    sent: list[str] = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append(text)

    class FakeCtx:
        bot = FakeBot()
        bot_data: dict = {}

    asyncio.run(tb.weekly_summary_job(FakeCtx()))
    assert len(sent) == 1
    assert "• LAAP 评估：" in sent[0]

    preview = tb.preview_weekly_summary(ref_now=datetime.datetime(2026, 12, 31, 16, 0, tzinfo=SG_TZ))
    assert "• LAAP 评估：" in preview["text"]
