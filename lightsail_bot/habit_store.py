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
VALID_SHIFT_MODES = ("rotating", "fixed")
DEFAULT_SHIFT_MODE = "rotating"
ALTERNATE_WEEKDAYS = (0, 2, 4)  # Monday, Wednesday, Friday
VALID_FEEDBACK_REASONS = ("bad_time", "useless_content", "too_tired", "forgot")


def _hhmm_to_minutes(hhmm: str) -> int:
    h, m = map(int, hhmm.strip().split(":"))
    return h * 60 + m


def _minutes_to_hhmm(total_min: int) -> str:
    clamped = max(0, min(23 * 60 + 59, int(round(total_min))))
    h, m = divmod(clamped, 60)
    return f"{h:02d}:{m:02d}"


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
                    date            TEXT PRIMARY KEY,
                    shift_type      TEXT NOT NULL,
                    sent_at         TEXT NOT NULL,
                    ignored         INTEGER NOT NULL DEFAULT 0,
                    responded_at    TEXT,
                    response_action TEXT,
                    shift_mode      TEXT NOT NULL DEFAULT 'rotating'
                );
                CREATE TABLE IF NOT EXISTS shift_overrides (
                    date       TEXT PRIMARY KEY,
                    shift_type TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shift_mode_settings (
                    id         INTEGER PRIMARY KEY CHECK (id = 1),
                    mode       TEXT NOT NULL DEFAULT 'rotating',
                    updated_at TEXT NOT NULL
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
                CREATE TABLE IF NOT EXISTS shift_time_adjustments (
                    shift_mode          TEXT NOT NULL DEFAULT 'rotating',
                    shift_type          TEXT NOT NULL,
                    adjusted_time       TEXT NOT NULL,
                    base_time           TEXT NOT NULL,
                    reason              TEXT NOT NULL DEFAULT '',
                    updated_at          TEXT NOT NULL,
                    announced_in_weekly INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (shift_mode, shift_type)
                );
                CREATE TABLE IF NOT EXISTS weekly_feedback (
                    iso_week   TEXT PRIMARY KEY,
                    reason     TEXT NOT NULL,
                    action     TEXT NOT NULL,
                    created_at TEXT NOT NULL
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
                CREATE TABLE IF NOT EXISTS answering_oq (
                    chat_id    INTEGER PRIMARY KEY,
                    filename   TEXT NOT NULL,
                    filepath   TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reading_thoughts (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    book               TEXT NOT NULL,
                    chapter            TEXT NOT NULL DEFAULT '',
                    thought            TEXT NOT NULL,
                    quote              TEXT NOT NULL DEFAULT '',
                    created_at         TEXT NOT NULL,
                    content_hash       TEXT NOT NULL UNIQUE,
                    last_reviewed_at   TEXT,
                    last_review_status TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_reading_thoughts_book ON reading_thoughts(book);
                CREATE INDEX IF NOT EXISTS idx_reading_thoughts_created ON reading_thoughts(created_at);
                CREATE TABLE IF NOT EXISTS reading_books (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    book           TEXT NOT NULL UNIQUE,
                    author         TEXT NOT NULL DEFAULT '',
                    finished_date  TEXT NOT NULL DEFAULT '',
                    summary        TEXT NOT NULL DEFAULT '',
                    card_synced_at TEXT,
                    updated_at     TEXT NOT NULL
                );
                """
            )
            # Safe migration for existing habit.db
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(push_log)").fetchall()
            }
            if "ignored" not in cols:
                conn.execute("ALTER TABLE push_log ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0")
            if "responded_at" not in cols:
                conn.execute("ALTER TABLE push_log ADD COLUMN responded_at TEXT")
            if "response_action" not in cols:
                conn.execute("ALTER TABLE push_log ADD COLUMN response_action TEXT")
            if "shift_mode" not in cols:
                conn.execute("ALTER TABLE push_log ADD COLUMN shift_mode TEXT NOT NULL DEFAULT 'rotating'")

            adj_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(shift_time_adjustments)").fetchall()
            }
            if adj_cols and "shift_mode" not in adj_cols:
                conn.executescript(
                    """
                    ALTER TABLE shift_time_adjustments RENAME TO shift_time_adjustments_legacy;
                    CREATE TABLE shift_time_adjustments (
                        shift_mode          TEXT NOT NULL DEFAULT 'rotating',
                        shift_type          TEXT NOT NULL,
                        adjusted_time       TEXT NOT NULL,
                        base_time           TEXT NOT NULL,
                        reason              TEXT NOT NULL DEFAULT '',
                        updated_at          TEXT NOT NULL,
                        announced_in_weekly INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (shift_mode, shift_type)
                    );
                    INSERT INTO shift_time_adjustments (
                        shift_mode, shift_type, adjusted_time, base_time, reason, updated_at, announced_in_weekly
                    )
                    SELECT 'rotating', shift_type, adjusted_time, base_time, reason, updated_at, announced_in_weekly
                    FROM shift_time_adjustments_legacy;
                    DROP TABLE shift_time_adjustments_legacy;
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
            conn.execute(
                """
                UPDATE push_log
                SET ignored = 0,
                    responded_at = COALESCE(responded_at, ?),
                    response_action = COALESCE(response_action, ?)
                WHERE date = ?
                """,
                (created_at, status, date_str),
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
        shift_mode: str | None = None,
    ) -> bool:
        """Record first daily push for date_str. Returns False if already recorded."""
        sent_at = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        mode = shift_mode if shift_mode in VALID_SHIFT_MODES else self.get_shift_mode()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO push_log (date, shift_type, sent_at, shift_mode)
                VALUES (?, ?, ?, ?)
                """,
                (date_str, shift_type, sent_at, mode),
            )
        return cur.rowcount == 1

    def get_shift_mode(self) -> str:
        """Return persisted shift mode ('rotating' | 'fixed'), defaulting to 'rotating'."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT mode FROM shift_mode_settings WHERE id = 1"
            ).fetchone()
        if not row or row["mode"] not in VALID_SHIFT_MODES:
            return DEFAULT_SHIFT_MODE
        return row["mode"]

    def set_shift_mode(
        self,
        mode: str,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Persist shift mode ('rotating' | 'fixed') without touching anti-ignore cadence state."""
        cleaned = (mode or "").strip().lower()
        if cleaned not in VALID_SHIFT_MODES:
            raise ValueError(f"Invalid shift mode: {mode}")
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO shift_mode_settings (id, mode, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    mode = excluded.mode,
                    updated_at = excluded.updated_at
                """,
                (cleaned, ts),
            )
        return {"mode": cleaned, "updated_at": ts}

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
            # Snooze counts as a push response (anti-ignore v2)
            conn.execute(
                """
                UPDATE push_log
                SET ignored = 0,
                    responded_at = COALESCE(responded_at, ?),
                    response_action = COALESCE(response_action, 'snooze')
                WHERE date = ?
                """,
                (base.isoformat(), date_str),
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

    # -----------------------------------------------------------------------
    # Active answering_oq session persistence (survives bot restart, 2h TTL)
    # -----------------------------------------------------------------------
    def set_answering_oq(
        self,
        chat_id: int,
        filename: str,
        filepath: str,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Persist active open-question answering session for chat_id."""
        created_at = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO answering_oq (chat_id, filename, filepath, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    filename = excluded.filename,
                    filepath = excluded.filepath,
                    created_at = excluded.created_at
                """,
                (int(chat_id), filename, filepath, created_at),
            )
        return {
            "chat_id": int(chat_id),
            "filename": filename,
            "filepath": filepath,
            "created_at": created_at,
        }

    def get_answering_oq(
        self,
        chat_id: int,
        now: datetime.datetime | None = None,
        ttl_seconds: int = 7200,
    ) -> dict[str, Any] | None:
        """Return active answering_oq for chat_id if within ttl_seconds; otherwise delete and return None."""
        current = now.astimezone(SG_TZ) if now else now_sg()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT chat_id, filename, filepath, created_at FROM answering_oq WHERE chat_id = ?",
                (int(chat_id),),
            ).fetchone()
            if not row:
                return None
            try:
                created_dt = datetime.datetime.fromisoformat(row["created_at"])
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=SG_TZ)
            except Exception:
                conn.execute("DELETE FROM answering_oq WHERE chat_id = ?", (int(chat_id),))
                return None

            if (current - created_dt).total_seconds() >= ttl_seconds:
                conn.execute("DELETE FROM answering_oq WHERE chat_id = ?", (int(chat_id),))
                return None
            return dict(row)

    def clear_answering_oq(self, chat_id: int) -> None:
        """Clear persisted answering_oq session for chat_id."""
        with self._connect() as conn:
            conn.execute("DELETE FROM answering_oq WHERE chat_id = ?", (int(chat_id),))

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
                "SELECT date, sent_at, responded_at FROM push_log WHERE ignored = 0 ORDER BY date ASC"
            ).fetchall()
            for row in rows:
                date_str = row["date"]
                sent_at = datetime.datetime.fromisoformat(row["sent_at"])
                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=SG_TZ)
                if current < sent_at + datetime.timedelta(hours=ignore_after_hours):
                    continue
                if row["responded_at"]:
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

    # -----------------------------------------------------------------------
    # Anti-ignore v2: shift time auto-tuning (>=14d, ±1h), response stats, weekly feedback
    # Separated by shift_mode ('rotating' | 'fixed') so modes never pollute each other.
    # -----------------------------------------------------------------------
    def get_shift_time_adjustments(self, shift_mode: str | None = None) -> dict[str, dict[str, Any]]:
        mode = shift_mode if shift_mode in VALID_SHIFT_MODES else self.get_shift_mode()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT shift_mode, shift_type, adjusted_time, base_time, reason, updated_at, announced_in_weekly
                FROM shift_time_adjustments
                WHERE shift_mode = ?
                """,
                (mode,),
            ).fetchall()
        return {r["shift_type"]: dict(r) for r in rows}

    def set_shift_time_adjustment(
        self,
        shift_type: str,
        adjusted_time: str,
        base_time: str,
        reason: str = "",
        now: datetime.datetime | None = None,
        announced_in_weekly: bool = False,
        shift_mode: str | None = None,
    ) -> dict[str, Any]:
        """Persist a shift push-time adjustment clamped strictly within base_time ± 60 min."""
        mode = shift_mode if shift_mode in VALID_SHIFT_MODES else self.get_shift_mode()
        base_min = _hhmm_to_minutes(base_time)
        req_min = _hhmm_to_minutes(adjusted_time)
        clamped_min = max(base_min - 60, min(base_min + 60, req_min))
        final_hhmm = _minutes_to_hhmm(clamped_min)
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO shift_time_adjustments (
                    shift_mode, shift_type, adjusted_time, base_time, reason, updated_at, announced_in_weekly
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shift_mode, shift_type) DO UPDATE SET
                    adjusted_time = excluded.adjusted_time,
                    base_time = excluded.base_time,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at,
                    announced_in_weekly = excluded.announced_in_weekly
                """,
                (mode, shift_type, final_hhmm, base_time, reason, ts, 1 if announced_in_weekly else 0),
            )
        return self.get_shift_time_adjustments(shift_mode=mode)[shift_type]

    def get_unannounced_time_adjustments(self, shift_mode: str | None = None) -> list[dict[str, Any]]:
        mode = shift_mode if shift_mode in VALID_SHIFT_MODES else self.get_shift_mode()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT shift_mode, shift_type, adjusted_time, base_time, reason, updated_at
                FROM shift_time_adjustments
                WHERE shift_mode = ? AND announced_in_weekly = 0
                ORDER BY shift_type ASC
                """,
                (mode,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_time_adjustments_announced(self, shift_mode: str | None = None) -> None:
        mode = shift_mode if shift_mode in VALID_SHIFT_MODES else self.get_shift_mode()
        with self._connect() as conn:
            conn.execute(
                "UPDATE shift_time_adjustments SET announced_in_weekly = 1 WHERE shift_mode = ?",
                (mode,),
            )

    def compute_and_apply_shift_time_tuning(
        self,
        base_times: dict[str, str],
        now: datetime.datetime | None = None,
        min_days: int = 14,
        min_samples_per_shift: int = 3,
        shift_mode: str | None = None,
    ) -> list[dict[str, Any]]:
        """After >= 14 days of push history in the given shift_mode, tune each shift's push time
        within base ± 1h toward the fastest-response time slot. Returns list of newly changed adjustments.
        """
        current = now.astimezone(SG_TZ) if now else now_sg()
        mode = shift_mode if shift_mode in VALID_SHIFT_MODES else self.get_shift_mode()
        with self._connect() as conn:
            first_row = conn.execute(
                "SELECT MIN(date) AS first_date FROM push_log WHERE shift_mode = ?",
                (mode,),
            ).fetchone()
            if not first_row or not first_row["first_date"]:
                return []
            first_date = datetime.date.fromisoformat(first_row["first_date"])
            if (current.date() - first_date).days < min_days:
                return []

            rows = conn.execute(
                """
                SELECT shift_type, sent_at, responded_at
                FROM push_log
                WHERE shift_mode = ? AND responded_at IS NOT NULL
                """,
                (mode,),
            ).fetchall()

        samples_by_shift: dict[str, list[tuple[int, float]]] = {}
        for r in rows:
            st = r["shift_type"]
            if st == "night":
                st = "late"
            if st not in base_times:
                continue
            try:
                sent_dt = datetime.datetime.fromisoformat(r["sent_at"])
                resp_dt = datetime.datetime.fromisoformat(r["responded_at"])
                if sent_dt.tzinfo is None:
                    sent_dt = sent_dt.replace(tzinfo=SG_TZ)
                if resp_dt.tzinfo is None:
                    resp_dt = resp_dt.replace(tzinfo=SG_TZ)
                delay_min = (resp_dt - sent_dt).total_seconds() / 60.0
                if delay_min < 0 or delay_min > 240:
                    continue
                resp_tod = resp_dt.hour * 60 + resp_dt.minute
                samples_by_shift.setdefault(st, []).append((resp_tod, delay_min))
            except Exception:
                continue

        existing = self.get_shift_time_adjustments(shift_mode=mode)
        changed: list[dict[str, Any]] = []

        for st, samples in samples_by_shift.items():
            if len(samples) < min_samples_per_shift:
                continue
            # Bucket responses into 15-min slots; pick the slot with lowest average response delay
            buckets: dict[int, list[float]] = {}
            for resp_tod, delay_min in samples:
                slot = int(round(resp_tod / 15.0)) * 15
                buckets.setdefault(slot, []).append(delay_min)

            best_slot = min(
                buckets.keys(),
                key=lambda s: (sum(buckets[s]) / len(buckets[s]), -len(buckets[s])),
            )
            base_str = base_times[st]
            base_min = _hhmm_to_minutes(base_str)
            clamped_min = max(base_min - 60, min(base_min + 60, best_slot))
            # Snap to 15-min increment
            snapped_min = int(round(clamped_min / 15.0)) * 15
            snapped_min = max(base_min - 60, min(base_min + 60, snapped_min))
            new_hhmm = _minutes_to_hhmm(snapped_min)

            prev_hhmm = existing[st]["adjusted_time"] if st in existing else base_str
            if new_hhmm != prev_hhmm:
                adj = self.set_shift_time_adjustment(
                    shift_type=st,
                    adjusted_time=new_hhmm,
                    base_time=base_str,
                    reason="auto_14d_fastest_slot",
                    now=current,
                    announced_in_weekly=False,
                    shift_mode=mode,
                )
                changed.append(adj)

        return changed

    def get_weekly_response_stats(
        self,
        ref_date: datetime.date | None = None,
        shift_mode: str | None = None,
    ) -> dict[str, Any]:
        """Return weekly response rate and per-shift breakdown for weekly summary."""
        target = ref_date or now_sg().date()
        week_dates = self.get_week_dates(target)
        start_str = week_dates[0].strftime("%Y-%m-%d")
        end_str = week_dates[-1].strftime("%Y-%m-%d")

        with self._connect() as conn:
            if shift_mode in VALID_SHIFT_MODES:
                rows = conn.execute(
                    """
                    SELECT date, shift_type, sent_at, responded_at, response_action
                    FROM push_log
                    WHERE date >= ? AND date <= ? AND shift_mode = ?
                    ORDER BY date ASC
                    """,
                    (start_str, end_str, shift_mode),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT date, shift_type, sent_at, responded_at, response_action
                    FROM push_log
                    WHERE date >= ? AND date <= ?
                    ORDER BY date ASC
                    """,
                    (start_str, end_str),
                ).fetchall()
            ev_dates = {
                r["date"]
                for r in conn.execute(
                    "SELECT DISTINCT date FROM habit_events WHERE date >= ? AND date <= ?",
                    (start_str, end_str),
                ).fetchall()
            }

        by_shift: dict[str, dict[str, Any]] = {}
        pushed_total = 0
        responded_total = 0

        for r in rows:
            st = "late" if r["shift_type"] == "night" else r["shift_type"]
            entry = by_shift.setdefault(st, {"pushed": 0, "responded": 0, "delays": []})
            entry["pushed"] += 1
            pushed_total += 1
            is_resp = bool(r["responded_at"]) or (r["date"] in ev_dates)
            if is_resp:
                entry["responded"] += 1
                responded_total += 1
                if r["responded_at"]:
                    try:
                        s_dt = datetime.datetime.fromisoformat(r["sent_at"])
                        r_dt = datetime.datetime.fromisoformat(r["responded_at"])
                        d_min = (r_dt - s_dt).total_seconds() / 60.0
                        if 0 <= d_min <= 240:
                            entry["delays"].append(d_min)
                    except Exception:
                        pass

        for entry in by_shift.values():
            delays = entry.pop("delays")
            entry["avg_delay_min"] = round(sum(delays) / len(delays), 1) if delays else None

        rate_pct = round((responded_total / pushed_total) * 100.0, 1) if pushed_total > 0 else 0.0
        return {
            "pushed_days": pushed_total,
            "responded_days": responded_total,
            "response_rate_pct": rate_pct,
            "by_shift": by_shift,
        }

    def apply_weekly_feedback(
        self,
        iso_week: str,
        reason: str,
        base_times: dict[str, str],
        now: datetime.datetime | None = None,
        shift_mode: str | None = None,
    ) -> dict[str, Any]:
        """Record weekly feedback reason and apply deterministic rule (no nagging, no extra pushes).

        Rules:
        - bad_time: shift push time by +30m (clamped within base ± 60m) for lowest-response shift
        - useless_content / too_tired: downgrade cadence to 'alternate' (keep 'paused' if already paused)
        - forgot: keep current schedule & cadence (never add reminders)
        """
        if reason not in VALID_FEEDBACK_REASONS:
            raise ValueError(f"Invalid feedback reason: {reason}")

        current = now.astimezone(SG_TZ) if now else now_sg()
        mode = shift_mode if shift_mode in VALID_SHIFT_MODES else self.get_shift_mode()
        detail: dict[str, Any] = {"iso_week": iso_week, "reason": reason, "shift_mode": mode}

        if reason == "bad_time":
            action = "shift_time"
            # Pick shift with lowest response rate this week in the active mode, else default
            stats = self.get_weekly_response_stats(current.date(), shift_mode=mode)
            by_shift = stats["by_shift"]
            target_shift = None
            if by_shift:
                target_shift = min(
                    by_shift.keys(),
                    key=lambda s: (
                        by_shift[s]["responded"] / max(1, by_shift[s]["pushed"]),
                        -by_shift[s]["pushed"],
                    ),
                )
            if not target_shift or target_shift not in base_times:
                target_shift = "fixed" if (mode == "fixed" and "fixed" in base_times) else next(iter(base_times.keys()), "early")
            base_str = base_times[target_shift]
            existing = self.get_shift_time_adjustments(shift_mode=mode).get(target_shift)
            cur_str = existing["adjusted_time"] if existing else base_str
            base_min = _hhmm_to_minutes(base_str)
            cur_min = _hhmm_to_minutes(cur_str)
            # Nudge +30m; if already at upper +60m cap, nudge -30m from base
            candidate = cur_min + 30 if cur_min + 30 <= base_min + 60 else base_min - 30
            adj = self.set_shift_time_adjustment(
                shift_type=target_shift,
                adjusted_time=_minutes_to_hhmm(candidate),
                base_time=base_str,
                reason="weekly_feedback_bad_time",
                now=current,
                announced_in_weekly=True,
                shift_mode=mode,
            )
            detail["shift_type"] = target_shift
            detail["new_time"] = adj["adjusted_time"]

        elif reason in ("useless_content", "too_tired"):
            action = "reduce_cadence"
            cur_mode = self.get_cadence_state()["mode"]
            if cur_mode != "paused":
                self.set_cadence_mode("alternate", now=current, reduced_notice_pending=False)
            detail["mode"] = self.get_cadence_state()["mode"]

        else:  # forgot
            action = "keep"
            detail["mode"] = self.get_cadence_state()["mode"]

        detail["action"] = action
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO weekly_feedback (iso_week, reason, action, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(iso_week) DO UPDATE SET
                    reason = excluded.reason,
                    action = excluded.action,
                    created_at = excluded.created_at
                """,
                (iso_week, reason, action, current.isoformat()),
            )
        return detail

    def get_weekly_feedback(self, iso_week: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT iso_week, reason, action, created_at FROM weekly_feedback WHERE iso_week = ?",
                (iso_week,),
            ).fetchone()
        return dict(row) if row else None

    def get_weekly_laap_metrics(self, ref_date: datetime.date | None = None) -> dict[str, Any]:
        """Compute weekly LAAP evaluation metrics strictly from existing habit.db tables (no prediction, no new capture).

        Returns:
            responded_days: int (0..7)
            ignored_days: int (0..7)
            cards_read: int (>=0)
            quiz_answered: int (>=0)
            quiz_correct: None (no right/wrong grading column exists in habit.db)
        """
        target = ref_date or now_sg().date()
        week_dates = self.get_week_dates(target)
        start_str = week_dates[0].strftime("%Y-%m-%d")
        end_str = week_dates[-1].strftime("%Y-%m-%d")

        responded_dates: set[str] = set()
        ignored_days = 0
        cards_read = 0
        quiz_answered = 0

        try:
            with self._connect() as conn:
                for r in conn.execute(
                    "SELECT DISTINCT date FROM habit_events WHERE date >= ? AND date <= ?",
                    (start_str, end_str),
                ).fetchall():
                    if r["date"]:
                        responded_dates.add(r["date"])

                for r in conn.execute(
                    "SELECT DISTINCT date FROM push_log WHERE date >= ? AND date <= ? AND responded_at IS NOT NULL",
                    (start_str, end_str),
                ).fetchall():
                    if r["date"]:
                        responded_dates.add(r["date"])

                ign_row = conn.execute(
                    "SELECT COUNT(DISTINCT date) AS cnt FROM push_log WHERE date >= ? AND date <= ? AND ignored = 1",
                    (start_str, end_str),
                ).fetchone()
                ignored_days = int(ign_row["cnt"]) if ign_row and ign_row["cnt"] is not None else 0

                try:
                    cr_row = conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM card_reads
                        WHERE substr(read_at, 1, 10) >= ? AND substr(read_at, 1, 10) <= ?
                        """,
                        (start_str, end_str),
                    ).fetchone()
                    cards_read = int(cr_row["cnt"]) if cr_row and cr_row["cnt"] is not None else 0
                except sqlite3.OperationalError:
                    cards_read = 0

                try:
                    oq_row = conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM oq_index
                        WHERE status = '已回答'
                          AND substr(updated_at, 1, 10) >= ? AND substr(updated_at, 1, 10) <= ?
                        """,
                        (start_str, end_str),
                    ).fetchone()
                    quiz_answered = int(oq_row["cnt"]) if oq_row and oq_row["cnt"] is not None else 0
                except sqlite3.OperationalError:
                    quiz_answered = 0
        except Exception:
            pass

        return {
            "start_date": start_str,
            "end_date": end_str,
            "responded_days": min(7, len(responded_dates)),
            "ignored_days": ignored_days,
            "cards_read": cards_read,
            "quiz_answered": quiz_answered,
            "quiz_correct": None,
        }


def format_weekly_laap_line(
    habit_store: HabitStore,
    screentime_store: Any | None = None,
    ref_date: datetime.date | None = None,
    st_summary: dict[str, Any] | None = None,
) -> str:
    """Format single-line LAAP weekly evaluation metrics from existing habit.db + screentime.db tables.

    Missing or unavailable values render as 0 or '—', never raising or fabricating numbers.
    """
    target = ref_date or now_sg().date()
    try:
        hm = habit_store.get_weekly_laap_metrics(target)
    except Exception:
        hm = {
            "responded_days": 0,
            "ignored_days": 0,
            "cards_read": 0,
            "quiz_answered": 0,
            "quiz_correct": None,
        }

    st_data = st_summary
    if st_data is None and screentime_store is not None:
        try:
            st_data = screentime_store.get_week_summary(target)
        except Exception:
            st_data = None

    if isinstance(st_data, dict):
        st_days = int(st_data.get("active_days") or 0)
        has_st = bool(st_data.get("has_data"))
        dist_str = f"{st_data['distraction_pct']}%" if has_st and st_data.get("distraction_pct") is not None else "—"
    else:
        st_days = 0
        dist_str = "—"

    quiz_ans = int(hm.get("quiz_answered") or 0)
    quiz_ok = hm.get("quiz_correct")
    quiz_ok_str = str(quiz_ok) if quiz_ok is not None else "—"

    return (
        f"• LAAP 评估：响应 {int(hm.get('responded_days') or 0)}/7"
        f" · 忽略 {int(hm.get('ignored_days') or 0)}天"
        f" · 屏时上报 {st_days}/7"
        f" · 分心 {dist_str}"
        f" · 卡片已读 {int(hm.get('cards_read') or 0)}"
        f" · 出题 {quiz_ans}/{quiz_ok_str}"
    )
