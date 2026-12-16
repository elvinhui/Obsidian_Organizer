"""Local SQLite store for v2 habit check-ins, shift overrides, push dedup, and snoozes.

Iron rules (v2):
- 生成的东西 7 天没人打开，就停产它。
- 完成率低时先砍习惯数量，不加提醒次数。
- 推送只推内容，不推任务名；跳过是合法选项。
"""

from __future__ import annotations

import datetime
import os
import sqlite3
from typing import Any

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

BOT_DIR = os.path.dirname(os.path.abspath(__file__))

HABITS_CONFIG: list[dict[str, str]] = [
    {"id": "mainline", "name": "主线 5 分钟"},
    {"id": "pause", "name": "停顿 2 分钟"},
]

HABIT_IDS: tuple[str, ...] = tuple(h["id"] for h in HABITS_CONFIG)
HABIT_NAME_BY_ID: dict[str, str] = {h["id"]: h["name"] for h in HABITS_CONFIG}

# Backward-compatible mapping for old inline buttons / legacy stats
LEGACY_HABIT_MAP: dict[str, str] = {
    "meditate": "pause",
    "stare": "pause",
    "nophone": "pause",
    "read": "mainline",
}

VALID_STATUSES = ("done", "skipped")


def get_sg_tz() -> datetime.tzinfo:
    """Return Asia/Singapore timezone (UTC+8), with fallback when tzdata is absent on Windows."""
    if ZoneInfo is not None:
        try:
            return ZoneInfo("Asia/Singapore")
        except ZoneInfoNotFoundError:
            pass
    return datetime.timezone(datetime.timedelta(hours=8))


SG_TZ = get_sg_tz()


def now_sg() -> datetime.datetime:
    """Current timezone-aware datetime in Asia/Singapore."""
    return datetime.datetime.now(SG_TZ)


def today_sg_str(now: datetime.datetime | None = None) -> str:
    """YYYY-MM-DD in Asia/Singapore."""
    dt = now.astimezone(SG_TZ) if now is not None else now_sg()
    return dt.strftime("%Y-%m-%d")


def resolve_habit_db_path(db_path: str | None = None) -> str:
    """Resolve HABIT_DB_PATH relative to lightsail_bot/ directory, never process CWD."""
    raw = db_path if db_path is not None else os.getenv("HABIT_DB_PATH", "habit.db")
    raw = (raw or "").strip() or "habit.db"
    if os.path.isabs(raw):
        return raw
    return os.path.join(BOT_DIR, raw)


def normalize_habit_id(habit_id: str) -> str | None:
    """Normalize current or legacy habit id to v2 habit id ('mainline' | 'pause')."""
    if not habit_id:
        return None
    cleaned = habit_id.strip().lower()
    if cleaned in HABIT_NAME_BY_ID:
        return cleaned
    return LEGACY_HABIT_MAP.get(cleaned)


class HabitStore:
    """SQLite persistence layer for v2 habit tracking."""

    def __init__(self, db_path: str | None = None):
        self.db_path = resolve_habit_db_path(db_path)
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS habit_events (
                    date       TEXT NOT NULL,
                    habit_id   TEXT NOT NULL,
                    status     TEXT NOT NULL,
                    source     TEXT NOT NULL DEFAULT 'push',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (date, habit_id)
                );
                CREATE TABLE IF NOT EXISTS push_log (
                    date       TEXT PRIMARY KEY,
                    shift_type TEXT NOT NULL,
                    sent_at    TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shift_overrides (
                    date       TEXT PRIMARY KEY,
                    shift_type TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS push_snoozes (
                    date       TEXT PRIMARY KEY,
                    due_at     TEXT NOT NULL,
                    sent       INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    def record_habit(
        self,
        date_str: str,
        habit_id: str,
        status: str,
        source: str = "push",
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Idempotently record a habit event.

        Rules:
        - Legacy habit ids are mapped to v2 ids.
        - 'done' overrides 'skipped'.
        - 'skipped' does NOT override 'done'.
        """
        norm_id = normalize_habit_id(habit_id)
        if norm_id is None:
            raise ValueError(f"Unknown habit_id: {habit_id}")
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}")

        created_at = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO habit_events (date, habit_id, status, source, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(date, habit_id) DO UPDATE SET
                    status = CASE
                        WHEN habit_events.status = 'done' AND excluded.status = 'skipped'
                        THEN 'done'
                        ELSE excluded.status
                    END,
                    source = CASE
                        WHEN habit_events.status = 'done' AND excluded.status = 'skipped'
                        THEN habit_events.source
                        ELSE excluded.source
                    END,
                    created_at = CASE
                        WHEN habit_events.status = 'done' AND excluded.status = 'skipped'
                        THEN habit_events.created_at
                        ELSE excluded.created_at
                    END
                """,
                (date_str, norm_id, status, source, created_at),
            )
            row = conn.execute(
                "SELECT date, habit_id, status, source, created_at FROM habit_events WHERE date = ? AND habit_id = ?",
                (date_str, norm_id),
            ).fetchone()
        return dict(row)

    def skip_all(
        self,
        date_str: str,
        source: str = "push",
        now: datetime.datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Mark all v2 habits as skipped for the given date (preserving any already-done habit)."""
        return [
            self.record_habit(date_str, hid, "skipped", source=source, now=now)
            for hid in HABIT_IDS
        ]

    def get_day_statuses(self, date_str: str) -> dict[str, str | None]:
        """Return {habit_id: 'done' | 'skipped' | None} for a single day."""
        result: dict[str, str | None] = {hid: None for hid in HABIT_IDS}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT habit_id, status FROM habit_events WHERE date = ?",
                (date_str,),
            ).fetchall()
        for row in rows:
            if row["habit_id"] in result:
                result[row["habit_id"]] = row["status"]
        return result

    @staticmethod
    def get_week_dates(ref_date: datetime.date) -> list[datetime.date]:
        """Return Monday..Sunday (7 dates) for the ISO week containing ref_date."""
        monday = ref_date - datetime.timedelta(days=ref_date.weekday())
        return [monday + datetime.timedelta(days=i) for i in range(7)]

    def get_week_stats(self, ref_date: datetime.date | None = None) -> dict[str, Any]:
        """Compute weekly habit completion and response stats (Monday..Sunday)."""
        target_date = ref_date or now_sg().date()
        week_dates = self.get_week_dates(target_date)
        date_strs = [d.strftime("%Y-%m-%d") for d in week_dates]

        events_by_date: dict[str, dict[str, str | None]] = {
            ds: {hid: None for hid in HABIT_IDS} for ds in date_strs
        }
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT date, habit_id, status FROM habit_events WHERE date >= ? AND date <= ?",
                (date_strs[0], date_strs[-1]),
            ).fetchall()
        for row in rows:
            ds = row["date"]
            hid = row["habit_id"]
            if ds in events_by_date and hid in events_by_date[ds]:
                events_by_date[ds][hid] = row["status"]

        done_by_habit: dict[str, int] = {hid: 0 for hid in HABIT_IDS}
        days_any_done = 0
        days_all_done = 0
        days_responded = 0
        days_detail: list[dict[str, Any]] = []

        weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        for idx, d in enumerate(week_dates):
            ds = d.strftime("%Y-%m-%d")
            day_map = events_by_date[ds]
            for hid in HABIT_IDS:
                if day_map[hid] == "done":
                    done_by_habit[hid] += 1
            if any(day_map[hid] == "done" for hid in HABIT_IDS):
                days_any_done += 1
            if all(day_map[hid] == "done" for hid in HABIT_IDS):
                days_all_done += 1
            if any(day_map[hid] in VALID_STATUSES for hid in HABIT_IDS):
                days_responded += 1
            days_detail.append(
                {
                    "date": ds,
                    "weekday": weekday_names[idx],
                    "statuses": day_map,
                }
            )

        iso_year, iso_week, _ = target_date.isocalendar()
        return {
            "iso_week": f"{iso_year}-W{iso_week:02d}",
            "start_date": date_strs[0],
            "end_date": date_strs[-1],
            "done_by_habit": done_by_habit,
            "days_any_done": days_any_done,
            "days_all_done": days_all_done,
            "days_responded": days_responded,
            "days": days_detail,
        }

    def has_pushed_today(self, date_str: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM push_log WHERE date = ?",
                (date_str,),
            ).fetchone()
        return row is not None

    def record_push_sent(
        self,
        date_str: str,
        shift_type: str,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Record first daily push for date_str. Returns False if already recorded."""
        sent_at = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO push_log (date, shift_type, sent_at)
                VALUES (?, ?, ?)
                """,
                (date_str, shift_type, sent_at),
            )
        return cur.rowcount == 1

    def set_shift_override(self, date_str: str, shift_type: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO shift_overrides (date, shift_type)
                VALUES (?, ?)
                ON CONFLICT(date) DO UPDATE SET shift_type = excluded.shift_type
                """,
                (date_str, shift_type),
            )

    def get_shift_override(self, date_str: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT shift_type FROM shift_overrides WHERE date = ?",
                (date_str,),
            ).fetchone()
        return row["shift_type"] if row else None

    def request_snooze(
        self,
        date_str: str,
        now: datetime.datetime | None = None,
        delay_hours: int = 2,
    ) -> datetime.datetime | None:
        """Schedule a single same-day snooze. Returns due_at if accepted, None if already snoozed today."""
        base = now.astimezone(SG_TZ) if now else now_sg()
        due_at = base + datetime.timedelta(hours=delay_hours)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO push_snoozes (date, due_at, sent)
                VALUES (?, ?, 0)
                """,
                (date_str, due_at.isoformat()),
            )
        if cur.rowcount == 0:
            return None
        return due_at

    def is_snooze_due(
        self,
        date_str: str,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Return True if an unsent snooze exists for date_str and its due_at has passed."""
        current = now.astimezone(SG_TZ) if now else now_sg()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT due_at, sent FROM push_snoozes WHERE date = ?",
                (date_str,),
            ).fetchone()
        if not row or row["sent"]:
            return False
        due_at = datetime.datetime.fromisoformat(row["due_at"])
        if due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=SG_TZ)
        return current >= due_at

    def mark_snooze_sent(self, date_str: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE push_snoozes SET sent = 1 WHERE date = ?",
                (date_str,),
            )

    def render_weekly_markdown(self, ref_date: datetime.date | None = None) -> tuple[str, str]:
        """Render weekly habit summary report. Returns (filename, markdown_content)."""
        stats = self.get_week_stats(ref_date)
        iso_week = stats["iso_week"]
        filename = f"习惯周报_{iso_week}.md"

        def fmt(status: str | None) -> str:
            if status == "done":
                return "✅ done"
            if status == "skipped":
                return "⏭ skipped"
            return "—"

        lines = [
            "---",
            f"周期: {iso_week}",
            f"日期范围: {stats['start_date']} ~ {stats['end_date']}",
            "标签: #习惯周报 #每周复盘",
            "---",
            f"# 📊 习惯周报（{iso_week}）",
            "",
            f"- **本周完成**：{stats['days_any_done']}/7 天（全完成 {stats['days_all_done']}/7 天）",
            f"- **本周已响应**（完成或跳过）：{stats['days_responded']}/7 天",
            f"- **主线 5 分钟**：{stats['done_by_habit']['mainline']}/7",
            f"- **停顿 2 分钟**：{stats['done_by_habit']['pause']}/7",
            "",
            "| 日期 | 星期 | 主线 5 分钟 | 停顿 2 分钟 |",
            "|---|---|---|---|",
        ]
        for day in stats["days"]:
            st = day["statuses"]
            lines.append(
                f"| {day['date']} | {day['weekday']} | {fmt(st['mainline'])} | {fmt(st['pause'])} |"
            )
        lines.append("")
        return filename, "\n".join(lines)
