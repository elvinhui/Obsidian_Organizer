"""Local SQLite store for v2 habit check-ins, shift overrides, push dedup, and snoozes.

Iron rules (v2):
- 生成的东西 7 天没人打开，就停产它。
- 完成率低时先砍习惯数量，不加提醒次数。
- 推送只推内容，不推任务名；跳过是合法选项。
"""

from __future__ import annotations

import datetime
import json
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
VALID_CADENCE_MODES = ("daily", "alternate", "paused")
ALTERNATE_WEEKDAYS = (0, 2, 4)  # Monday, Wednesday, Friday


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
                    sent_at    TEXT NOT NULL,
                    ignored    INTEGER NOT NULL DEFAULT 0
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
                CREATE TABLE IF NOT EXISTS push_cadence (
                    id                     INTEGER PRIMARY KEY CHECK (id = 1),
                    mode                   TEXT NOT NULL DEFAULT 'daily',
                    updated_at             TEXT NOT NULL,
                    reduced_notice_pending INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS card_reads (
                    card_title TEXT PRIMARY KEY,
                    read_at    TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oq_index (
                    filename     TEXT PRIMARY KEY,
                    filepath     TEXT NOT NULL,
                    source_cards TEXT NOT NULL DEFAULT '[]',
                    status       TEXT NOT NULL DEFAULT '',
                    mtime        REAL NOT NULL DEFAULT 0,
                    updated_at   TEXT NOT NULL
                );
                """
            )
            # Safe migration for existing habit.db created before ignored column existed
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(push_log)").fetchall()
            }
            if "ignored" not in cols:
                conn.execute("ALTER TABLE push_log ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0")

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
            conn.execute(
                "UPDATE push_log SET ignored = 0 WHERE date = ?",
                (date_str,),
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

    def mark_card_read(
        self,
        card_title: str,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Record that the user clicked '读过了' on a card (Phase 2.5)."""
        clean = (card_title or "").strip()
        if not clean:
            return False
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO card_reads (card_title, read_at)
                VALUES (?, ?)
                ON CONFLICT(card_title) DO UPDATE SET read_at = excluded.read_at
                """,
                (clean, ts),
            )
        return True

    def get_read_card_titles(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT card_title FROM card_reads").fetchall()
        return {row["card_title"] for row in rows}

    def is_card_read(self, card_title: str) -> bool:
        clean = (card_title or "").strip()
        if not clean:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM card_reads WHERE card_title = ?",
                (clean,),
            ).fetchone()
        return row is not None

    # -----------------------------------------------------------------------
    # Open Questions local index (avoids scanning 160+ FUSE files on click)
    # -----------------------------------------------------------------------
    def get_oq_index_map(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT filename, filepath, source_cards, status, mtime FROM oq_index"
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                cards = json.loads(r["source_cards"] or "[]")
                if not isinstance(cards, list):
                    cards = []
            except Exception:
                cards = []
            result[r["filename"]] = {
                "filename": r["filename"],
                "filepath": r["filepath"],
                "source_cards": cards,
                "status": r["status"] or "",
                "mtime": float(r["mtime"] or 0.0),
            }
        return result

    def upsert_oq_index(
        self,
        filename: str,
        filepath: str,
        source_cards: list[str],
        status: str,
        mtime: float,
    ) -> None:
        now_iso = now_sg().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO oq_index (filename, filepath, source_cards, status, mtime, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(filename) DO UPDATE SET
                    filepath = excluded.filepath,
                    source_cards = excluded.source_cards,
                    status = excluded.status,
                    mtime = excluded.mtime,
                    updated_at = excluded.updated_at
                """,
                (
                    filename,
                    filepath,
                    json.dumps(list(source_cards), ensure_ascii=False),
                    status,
                    float(mtime),
                    now_iso,
                ),
            )

    def delete_oq_index_missing(self, existing_filenames: set[str]) -> int:
        with self._connect() as conn:
            rows = conn.execute("SELECT filename FROM oq_index").fetchall()
            stale = [r["filename"] for r in rows if r["filename"] not in existing_filenames]
            for fn in stale:
                conn.execute("DELETE FROM oq_index WHERE filename = ?", (fn,))
        return len(stale)

    def update_oq_index_status(self, filename: str, status: str) -> None:
        now_iso = now_sg().isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE oq_index SET status = ?, updated_at = ? WHERE filename = ?",
                (status, now_iso, filename),
            )

    def query_oq_candidates(
        self,
        card_titles: set[str] | None = None,
        exclude_filename: str | None = None,
        require_linked: bool = False,
    ) -> list[dict[str, Any]]:
        """Query open questions with status='持续迭代' from local index (zero FUSE reads)."""
        idx = self.get_oq_index_map()
        matches: list[dict[str, Any]] = []
        for fn, entry in idx.items():
            if exclude_filename and fn == exclude_filename:
                continue
            if entry["status"] != "持续迭代":
                continue
            linked = entry["source_cards"]
            if require_linked:
                if not linked:
                    continue
                if card_titles is not None and not any(c in card_titles for c in linked):
                    continue
            else:
                if card_titles is not None and linked and not any(c in card_titles for c in linked):
                    continue
            matches.append(entry)
        return matches

    def get_cadence_state(self) -> dict[str, Any]:
        """Return current push cadence state ({mode, updated_at, reduced_notice_pending})."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT mode, updated_at, reduced_notice_pending FROM push_cadence WHERE id = 1"
            ).fetchone()
        if not row:
            return {
                "mode": "daily",
                "updated_at": None,
                "reduced_notice_pending": False,
            }
        return {
            "mode": row["mode"],
            "updated_at": row["updated_at"],
            "reduced_notice_pending": bool(row["reduced_notice_pending"]),
        }

    def set_cadence_mode(
        self,
        mode: str,
        now: datetime.datetime | None = None,
        reduced_notice_pending: bool = False,
    ) -> dict[str, Any]:
        if mode not in VALID_CADENCE_MODES:
            raise ValueError(f"Invalid cadence mode: {mode}")
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO push_cadence (id, mode, updated_at, reduced_notice_pending)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    mode = excluded.mode,
                    updated_at = excluded.updated_at,
                    reduced_notice_pending = excluded.reduced_notice_pending
                """,
                (mode, ts, 1 if reduced_notice_pending else 0),
            )
        return self.get_cadence_state()

    def clear_reduced_notice(self) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE push_cadence SET reduced_notice_pending = 0 WHERE id = 1")

    def mark_ignored_pushes(
        self,
        now: datetime.datetime | None = None,
        ignore_after_hours: int = 4,
    ) -> list[str]:
        """Mark pushes with no button response >= ignore_after_hours after sent_at as ignored."""
        current = now.astimezone(SG_TZ) if now else now_sg()
        newly_ignored: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT date, sent_at FROM push_log WHERE ignored = 0 ORDER BY date ASC"
            ).fetchall()
            for row in rows:
                date_str = row["date"]
                sent_at = datetime.datetime.fromisoformat(row["sent_at"])
                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=SG_TZ)
                if current < sent_at + datetime.timedelta(hours=ignore_after_hours):
                    continue
                responded = conn.execute(
                    "SELECT 1 FROM habit_events WHERE date = ? LIMIT 1",
                    (date_str,),
                ).fetchone()
                if responded is None:
                    conn.execute(
                        "UPDATE push_log SET ignored = 1 WHERE date = ?",
                        (date_str,),
                    )
                    newly_ignored.append(date_str)
        return newly_ignored

    def evaluate_cadence(
        self,
        now: datetime.datetime | None = None,
        ignore_after_hours: int = 4,
    ) -> dict[str, Any]:
        """Apply v2 anti-ignore rules (1.7):
        - Push with no response after 4h -> marked ignored.
        - 3 consecutive ignored pushes in daily mode -> downgrade to 'alternate' (Mon/Wed/Fri)
          and set reduced_notice_pending=True.
        - In 'alternate' mode for >= 7 days with < 2 responded days in last 7 days -> auto 'paused'.
        Iron rule: low response rate ONLY reduces frequency or pauses; never adds reminders.
        """
        current = now.astimezone(SG_TZ) if now else now_sg()
        self.mark_ignored_pushes(now=current, ignore_after_hours=ignore_after_hours)
        state = self.get_cadence_state()
        mode = state["mode"]

        if mode == "daily":
            # Only consider pushes that have either been responded to or elapsed >= ignore_after_hours
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT date, sent_at, ignored FROM push_log ORDER BY date DESC LIMIT 10"
                ).fetchall()
                settled_ignored: list[int] = []
                for row in rows:
                    date_str = row["date"]
                    if row["ignored"]:
                        settled_ignored.append(1)
                        continue
                    responded = conn.execute(
                        "SELECT 1 FROM habit_events WHERE date = ? LIMIT 1",
                        (date_str,),
                    ).fetchone()
                    if responded is not None:
                        settled_ignored.append(0)
                    # Unsettled push (< 4h old and no response yet) is skipped
                if len(settled_ignored) >= 3 and all(x == 1 for x in settled_ignored[:3]):
                    return self.set_cadence_mode(
                        "alternate", now=current, reduced_notice_pending=True
                    )

        elif mode == "alternate" and state["updated_at"]:
            changed_at = datetime.datetime.fromisoformat(state["updated_at"])
            if changed_at.tzinfo is None:
                changed_at = changed_at.replace(tzinfo=SG_TZ)
            if current >= changed_at + datetime.timedelta(days=7):
                window_start = (current.date() - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
                window_end = current.date().strftime("%Y-%m-%d")
                with self._connect() as conn:
                    row = conn.execute(
                        """
                        SELECT COUNT(DISTINCT date) AS cnt
                        FROM habit_events
                        WHERE date >= ? AND date <= ?
                        """,
                        (window_start, window_end),
                    ).fetchone()
                responded_days = row["cnt"] if row else 0
                if responded_days < 2:
                    return self.set_cadence_mode(
                        "paused", now=current, reduced_notice_pending=False
                    )

        return state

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
