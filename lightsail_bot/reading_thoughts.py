"""Reading thoughts pipeline: format-free ingestion -> habit.db storage -> Obsidian reading card -> weekly review.

Features:
1. WeChat Read (微信读书) export detection & parsing (book, author, chapter, thought, quote, date).
2. Single-thought capture: text starting with '想法：'/'想法:' or voice starting with '读书想法' (uses latest book).
3. SQLite persistence in habit.db (`reading_thoughts` + `reading_books`), SHA-256 dedup on thought+quote.
4. On-demand Obsidian reading card generation (`07 洞见库_Insights/读书_<书名>.md`) when a book reaches >= 5 thoughts.
5. Weekly review random pick (4-week non-repeat cooldown; omitted when no eligible thoughts exist).
"""

from __future__ import annotations

import datetime
import hashlib
import os
import random
import re
import sqlite3
import sys
from typing import Any

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ, now_sg, resolve_habit_db_path

READING_CARD_MIN_THOUGHTS = 5
REVIEW_COOLDOWN_DAYS = 28
VALID_REVIEW_STATUSES: tuple[str, ...] = ("used", "not_used", "skipped")
WEREAD_MARKERS: tuple[str, ...] = ("发表想法", "原文：", "来自微信读书")
INSIGHTS_SUBDIR = "07 洞见库_Insights"
DEFAULT_UNKNOWN_BOOK = "未命名书籍"

_TEXT_THOUGHT_PREFIX_RE = re.compile(r"^\s*想法[：:]\s*(.+)$", re.DOTALL)
_VOICE_THOUGHT_PREFIX_RE = re.compile(r"^\s*读书想法[：:，,。.\s]*(.+)$", re.DOTALL)
_THOUGHT_HEADER_RE = re.compile(
    r"^\s*(?:>\s*)?(?:(\d{4})[./\-年](\d{1,2})[./\-月](\d{1,2})日?\s*)?发表想法\s*[：:]?\s*(.*)$"
)
_QUOTE_START_RE = re.compile(r"^\s*(?:>\s*)?原文[：:]\s*(.*)$")
_CHAPTER_RE = re.compile(r"^\s*(?:[◆❖◇■●]|#{2,4}\s+)\s*(.+?)\s*$")
_FOOTER_RE = re.compile(r"^\s*(?:[-—–]{1,4}\s*)?来自微信读书.*$")
_NOTES_COUNT_RE = re.compile(r"^\s*(?:共\s*)?\d+\s*[个条]笔记\s*$")
_HIGHLIGHT_RE = re.compile(r"^\s*>>\s*")
_BOOK_TITLE_BRACKET_RE = re.compile(r"《([^》]+)》")
_AUTHOR_PREFIX_RE = re.compile(r"^\s*作者[：:]\s*(.+?)\s*$")
_ILLEGAL_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|]')

READING_SCHEMA_SQL = """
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


def compute_thought_hash(thought: str, quote: str = "") -> str:
    """Deterministic SHA-256 hash over normalized (thought, quote) for dedup."""
    norm_thought = re.sub(r"\s+", " ", (thought or "").strip())
    norm_quote = re.sub(r"\s+", " ", (quote or "").strip())
    payload = f"{norm_thought}\x1f{norm_quote}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def is_weread_export(text: str) -> bool:
    """Return True if text contains WeChat Read export markers."""
    if not text or not text.strip():
        return False
    return any(marker in text for marker in WEREAD_MARKERS)


def parse_single_text_thought(text: str) -> str | None:
    """Extract thought body if text begins with '想法：' or '想法:'."""
    if not text:
        return None
    m = _TEXT_THOUGHT_PREFIX_RE.match(text)
    if not m:
        return None
    body = m.group(1).strip()
    return body if body else None


def parse_single_voice_thought(transcript: str) -> str | None:
    """Extract thought body if voice transcript begins with '读书想法'."""
    if not transcript:
        return None
    m = _VOICE_THOUGHT_PREFIX_RE.match(transcript)
    if not m:
        return None
    body = m.group(1).strip()
    return body if body else None


def sanitize_book_filename(book: str) -> str:
    """Sanitize book title for cross-platform Obsidian filename without introducing trailing spaces."""
    cleaned = _ILLEGAL_FILENAME_CHARS_RE.sub("_", (book or "").strip()).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or DEFAULT_UNKNOWN_BOOK


def get_reading_card_rel_path(book: str) -> str:
    """Return vault-relative path: 07 洞见库_Insights/读书_<书名>.md."""
    return f"{INSIGHTS_SUBDIR}/读书_{sanitize_book_filename(book)}.md"


def get_reading_card_path(base_path: str, book: str) -> str:
    """Return absolute path to the Obsidian reading card."""
    return os.path.join(base_path, INSIGHTS_SUBDIR, f"读书_{sanitize_book_filename(book)}.md")


def format_ingest_reply(book: str, added: int, total: int) -> tuple[str, bool]:
    """Build concise confirmation message and whether reading-card sync button should be shown."""
    base = f"记下了 {added} 条，《{book}》累计 {total} 条"
    if total >= READING_CARD_MIN_THOUGHTS:
        return f"{base}\n够生成读书卡了，要同步进 Obsidian 吗", True
    return base, False


def format_weekly_review_line(item: dict[str, Any], max_thought_len: int = 120) -> str:
    """Format the single reading-thought review line appended to Sunday 16:00 weekly summary."""
    book = (item.get("book") or DEFAULT_UNKNOWN_BOOK).strip()
    raw_thought = re.sub(r"\s+", " ", (item.get("thought") or "").strip())
    if len(raw_thought) > max_thought_len:
        raw_thought = raw_thought[: max_thought_len - 1].rstrip() + "…"
    return f"• 读书复盘（《{book}》）：「{raw_thought}」——这条这周用上了吗？"


def _clean_book_title(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r"^#+\s*", "", s).strip()
    m = _BOOK_TITLE_BRACKET_RE.search(s)
    if m:
        return m.group(1).strip()
    return s.strip("《》 ").strip()


def _extract_header_meta(lines: list[str]) -> tuple[str, str, int]:
    """Extract (book, author, body_start_index) from WeChat Read export lines."""
    book = ""
    author = ""

    # 1. Check footer for `来自微信读书《书名》`
    for line in reversed(lines):
        if _FOOTER_RE.match(line):
            m = _BOOK_TITLE_BRACKET_RE.search(line)
            if m:
                book = m.group(1).strip()
                break

    # 2. Inspect header lines before first structural marker
    header_entries: list[tuple[int, str]] = []
    notes_count_idx: int | None = None
    first_body_idx = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if (
            _CHAPTER_RE.match(line)
            or _THOUGHT_HEADER_RE.match(line)
            or _QUOTE_START_RE.match(line)
            or _HIGHLIGHT_RE.match(line)
            or _FOOTER_RE.match(line)
        ):
            first_body_idx = idx
            break
        if _NOTES_COUNT_RE.match(line):
            notes_count_idx = idx
            first_body_idx = idx + 1
            break
        header_entries.append((idx, stripped))

    consumed_header_end = (notes_count_idx + 1) if notes_count_idx is not None else 0

    # Parse explicit author lines & bracketed book title from header
    non_author_headers: list[tuple[int, str]] = []
    for idx, h in header_entries:
        am = _AUTHOR_PREFIX_RE.match(h)
        if am:
            author = am.group(1).strip()
            consumed_header_end = max(consumed_header_end, idx + 1)
            continue
        non_author_headers.append((idx, h))

    if non_author_headers:
        # Check if any header line has 《...》
        bracket_idx: int | None = None
        for i, (line_idx, h) in enumerate(non_author_headers):
            m = _BOOK_TITLE_BRACKET_RE.search(h)
            if m:
                book = m.group(1).strip()
                bracket_idx = i
                consumed_header_end = max(consumed_header_end, line_idx + 1)
                # If another short line follows right after the title before body, treat as author
                if not author and i + 1 < len(non_author_headers):
                    next_line_idx, cand_author = non_author_headers[i + 1]
                    if len(cand_author) <= 30 and not any(ch in cand_author for ch in ("。", "！", "？", "，", ",")):
                        author = cand_author
                        consumed_header_end = max(consumed_header_end, next_line_idx + 1)
                break

        # If notes count line (`11个笔记`) was present, preceding lines are reliably [book, author?]
        if not book and notes_count_idx is not None:
            book = _clean_book_title(non_author_headers[0][1])
            consumed_header_end = max(consumed_header_end, notes_count_idx + 1)
            if not author and len(non_author_headers) >= 2:
                cand_author = non_author_headers[1][1]
                if len(cand_author) <= 30:
                    author = cand_author
        elif not book and bracket_idx is None:
            # If the body starts with `◆` chapter or `发表想法`, a short top line is the book title
            if first_body_idx < len(lines) and (
                _CHAPTER_RE.match(lines[first_body_idx]) or _THOUGHT_HEADER_RE.match(lines[first_body_idx])
            ):
                first_hdr_idx, cand_title = non_author_headers[0]
                if len(cand_title) <= 60 and not any(ch in cand_title for ch in ("。", "？", "！")):
                    book = _clean_book_title(cand_title)
                    consumed_header_end = max(consumed_header_end, first_hdr_idx + 1)
                    if not author and len(non_author_headers) >= 2:
                        second_hdr_idx, cand_author = non_author_headers[1]
                        if len(cand_author) <= 30 and not any(ch in cand_author for ch in ("。", "？", "！", "，", ",")):
                            author = cand_author
                            consumed_header_end = max(consumed_header_end, second_hdr_idx + 1)

    body_start = consumed_header_end
    return book, author, body_start


def _strip_quote_prefix(line: str) -> str:
    return re.sub(r"^\s*>\s?", "", line)


def parse_weread_export(
    text: str,
    default_book: str | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Parse raw WeChat Read export text into structured book metadata and thoughts list."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    default_date = (now.astimezone(SG_TZ) if now else now_sg()).strftime("%Y-%m-%d")

    book, author, body_start = _extract_header_meta(lines)
    resolved_book = book or (default_book or "").strip() or DEFAULT_UNKNOWN_BOOK

    items: list[dict[str, str]] = []
    has_thought_marker = any(_THOUGHT_HEADER_RE.match(ln) for ln in lines)

    if has_thought_marker:
        current_chapter = ""
        state = "idle"  # idle | thought | quote
        cur_date = default_date
        cur_chapter = ""
        cur_thought_lines: list[str] = []
        cur_quote_lines: list[str] = []

        def flush() -> None:
            nonlocal cur_thought_lines, cur_quote_lines
            thought_txt = "\n".join(cur_thought_lines).strip()
            quote_txt = "\n".join(cur_quote_lines).strip()
            if thought_txt:
                items.append(
                    {
                        "book": resolved_book,
                        "chapter": cur_chapter,
                        "thought": thought_txt,
                        "quote": quote_txt,
                        "created_at": cur_date,
                    }
                )
            cur_thought_lines = []
            cur_quote_lines = []

        for line in lines[body_start:]:
            if _FOOTER_RE.match(line):
                flush()
                state = "idle"
                continue

            if _NOTES_COUNT_RE.match(line):
                continue

            cm = _CHAPTER_RE.match(line)
            if cm:
                flush()
                current_chapter = cm.group(1).strip()
                state = "idle"
                continue

            tm = _THOUGHT_HEADER_RE.match(line)
            if tm:
                flush()
                y, mo, d, trailing = tm.groups()
                if y and mo and d:
                    cur_date = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
                else:
                    cur_date = default_date
                cur_chapter = current_chapter
                cur_thought_lines = [trailing.strip()] if trailing and trailing.strip() else []
                cur_quote_lines = []
                state = "thought"
                continue

            if _HIGHLIGHT_RE.match(line):
                flush()
                state = "idle"
                continue

            qm = _QUOTE_START_RE.match(line)
            if qm:
                if state == "thought":
                    state = "quote"
                    q_first = qm.group(1).strip()
                    if q_first:
                        cur_quote_lines.append(q_first)
                elif state == "quote":
                    q_extra = qm.group(1).strip()
                    if q_extra:
                        cur_quote_lines.append(q_extra)
                continue

            cleaned = _strip_quote_prefix(line).strip()
            if state == "thought":
                if cleaned:
                    cur_thought_lines.append(cleaned)
            elif state == "quote":
                if cleaned:
                    cur_quote_lines.append(cleaned)

        flush()
    else:
        # Fallback: WeChat Read share format without `发表想法` header, e.g.:
        # <thought>\n\n原文：<quote>\n\n——来自微信读书《书名》
        current_chapter = ""
        thought_buf: list[str] = []
        quote_buf: list[str] = []
        in_quote = False

        def flush_pair() -> None:
            nonlocal thought_buf, quote_buf, in_quote
            thought_txt = "\n".join(thought_buf).strip()
            quote_txt = "\n".join(quote_buf).strip()
            if thought_txt:
                items.append(
                    {
                        "book": resolved_book,
                        "chapter": current_chapter,
                        "thought": thought_txt,
                        "quote": quote_txt,
                        "created_at": default_date,
                    }
                )
            thought_buf = []
            quote_buf = []
            in_quote = False

        for line in lines[body_start:]:
            if _FOOTER_RE.match(line):
                flush_pair()
                continue
            if _NOTES_COUNT_RE.match(line):
                continue
            cm = _CHAPTER_RE.match(line)
            if cm:
                flush_pair()
                current_chapter = cm.group(1).strip()
                continue
            if _HIGHLIGHT_RE.match(line):
                flush_pair()
                continue
            qm = _QUOTE_START_RE.match(line)
            if qm:
                if in_quote:
                    flush_pair()
                in_quote = True
                first_q = qm.group(1).strip()
                if first_q:
                    quote_buf.append(first_q)
                continue

            cleaned = _strip_quote_prefix(line).strip()
            if not cleaned:
                if in_quote and quote_buf:
                    flush_pair()
                continue

            # Skip standalone book title/author lines if they appear right at start
            if not in_quote and not thought_buf:
                if book and _clean_book_title(cleaned) == book and _BOOK_TITLE_BRACKET_RE.search(cleaned):
                    continue
                if _AUTHOR_PREFIX_RE.match(cleaned):
                    continue

            if in_quote:
                quote_buf.append(cleaned)
            else:
                thought_buf.append(cleaned)

        if in_quote or (thought_buf and any(_FOOTER_RE.match(ln) for ln in lines)):
            flush_pair()

    return {
        "book": resolved_book,
        "author": author,
        "items": items,
    }


class ReadingThoughtStore:
    """SQLite persistence layer for reading thoughts and book metadata inside habit.db."""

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
            conn.executescript(READING_SCHEMA_SQL)

    def upsert_book_meta(
        self,
        book: str,
        author: str | None = None,
        finished_date: str | None = None,
        summary: str | None = None,
        overwrite: bool = False,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Ensure book exists in reading_books and optionally update metadata without clobbering existing fields."""
        clean_book = (book or "").strip() or DEFAULT_UNKNOWN_BOOK
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, book, author, finished_date, summary, card_synced_at, updated_at FROM reading_books WHERE book = ?",
                (clean_book,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO reading_books (book, author, finished_date, summary, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        clean_book,
                        (author or "").strip(),
                        (finished_date or "").strip(),
                        (summary or "").strip(),
                        ts,
                    ),
                )
            else:
                new_author = row["author"]
                new_finished = row["finished_date"]
                new_summary = row["summary"]
                if author is not None and (overwrite or (not new_author and author.strip())):
                    new_author = author.strip()
                if finished_date is not None and (overwrite or (not new_finished and finished_date.strip())):
                    new_finished = finished_date.strip()
                if summary is not None and (overwrite or (not new_summary and summary.strip())):
                    new_summary = summary.strip()
                conn.execute(
                    """
                    UPDATE reading_books
                    SET author = ?, finished_date = ?, summary = ?, updated_at = ?
                    WHERE book = ?
                    """,
                    (new_author, new_finished, new_summary, ts, clean_book),
                )
            updated = conn.execute(
                "SELECT id, book, author, finished_date, summary, card_synced_at, updated_at FROM reading_books WHERE book = ?",
                (clean_book,),
            ).fetchone()
        return dict(updated)

    def get_book_meta(self, book: str) -> dict[str, Any] | None:
        clean_book = (book or "").strip()
        if not clean_book:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, book, author, finished_date, summary, card_synced_at, updated_at FROM reading_books WHERE book = ?",
                (clean_book,),
            ).fetchone()
        return dict(row) if row else None

    def get_book_by_id(self, book_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, book, author, finished_date, summary, card_synced_at, updated_at FROM reading_books WHERE id = ?",
                (int(book_id),),
            ).fetchone()
        return dict(row) if row else None

    def get_latest_book(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT book FROM reading_thoughts ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row and row["book"]:
                return row["book"]
            b_row = conn.execute(
                "SELECT book FROM reading_books ORDER BY updated_at DESC, id DESC LIMIT 1"
            ).fetchone()
        return b_row["book"] if b_row else None

    def add_thoughts(
        self,
        book: str,
        items: list[dict[str, Any]],
        author: str = "",
        finished_date: str = "",
        summary: str = "",
        overwrite_meta: bool = False,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Insert reading thoughts with SHA-256 (thought+quote) dedup."""
        clean_book = (book or "").strip() or DEFAULT_UNKNOWN_BOOK
        current = now.astimezone(SG_TZ) if now else now_sg()
        default_created = current.strftime("%Y-%m-%d")

        meta = self.upsert_book_meta(
            clean_book,
            author=author if author else None,
            finished_date=finished_date if finished_date else None,
            summary=summary if summary else None,
            overwrite=overwrite_meta,
            now=current,
        )

        added = 0
        skipped = 0
        with self._connect() as conn:
            for item in items:
                thought = (item.get("thought") or "").strip()
                if not thought:
                    continue
                quote = (item.get("quote") or "").strip()
                chapter = (item.get("chapter") or "").strip()
                created_at = (item.get("created_at") or "").strip() or default_created
                item_book = (item.get("book") or "").strip() or clean_book
                content_hash = compute_thought_hash(thought, quote)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO reading_thoughts
                        (book, chapter, thought, quote, created_at, content_hash)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (item_book, chapter, thought, quote, created_at, content_hash),
                )
                if cur.rowcount == 1:
                    added += 1
                else:
                    skipped += 1

            total_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM reading_thoughts WHERE book = ?",
                (clean_book,),
            ).fetchone()
        total = int(total_row["cnt"]) if total_row else 0
        return {
            "book": clean_book,
            "book_id": meta["id"],
            "added": added,
            "skipped": skipped,
            "total": total,
            "ready_for_card": total >= READING_CARD_MIN_THOUGHTS,
        }

    def ingest_weread_export(
        self,
        text: str,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Parse a raw WeChat Read export and store deduplicated thoughts."""
        latest = self.get_latest_book()
        parsed = parse_weread_export(text, default_book=latest, now=now)
        return self.add_thoughts(
            book=parsed["book"],
            items=parsed["items"],
            author=parsed.get("author", ""),
            now=now,
        )

    def ingest_single_thought(
        self,
        thought: str,
        quote: str = "",
        book: str | None = None,
        chapter: str = "",
        created_at: str | None = None,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Store a single reading thought, defaulting book to the most recent book."""
        target_book = (book or "").strip() or self.get_latest_book() or DEFAULT_UNKNOWN_BOOK
        current = now.astimezone(SG_TZ) if now else now_sg()
        ts = (created_at or "").strip() or current.strftime("%Y-%m-%d")
        return self.add_thoughts(
            book=target_book,
            items=[
                {
                    "book": target_book,
                    "chapter": chapter,
                    "thought": thought,
                    "quote": quote,
                    "created_at": ts,
                }
            ],
            now=current,
        )

    def count_thoughts_for_book(self, book: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM reading_thoughts WHERE book = ?",
                ((book or "").strip(),),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_thoughts_for_book(self, book: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, book, chapter, thought, quote, created_at, content_hash,
                       last_reviewed_at, last_review_status
                FROM reading_thoughts
                WHERE book = ?
                ORDER BY created_at ASC, id ASC
                """,
                ((book or "").strip(),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_thought_by_id(self, thought_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, book, chapter, thought, quote, created_at, content_hash,
                       last_reviewed_at, last_review_status
                FROM reading_thoughts
                WHERE id = ?
                """,
                (int(thought_id),),
            ).fetchone()
        return dict(row) if row else None

    def mark_card_synced(self, book: str, now: datetime.datetime | None = None) -> None:
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE reading_books SET card_synced_at = ?, updated_at = ? WHERE book = ?",
                (ts, ts, (book or "").strip()),
            )

    def render_reading_card(
        self,
        book: str,
        require_min_thoughts: bool = True,
    ) -> tuple[str, str]:
        """Render Obsidian reading card markdown for `book`.

        Returns (filename, markdown_content).
        Raises ValueError when `require_min_thoughts=True` and thought count < 5.
        """
        clean_book = (book or "").strip()
        thoughts = self.get_thoughts_for_book(clean_book)
        if require_min_thoughts and len(thoughts) < READING_CARD_MIN_THOUGHTS:
            raise ValueError(
                f"《{clean_book}》当前仅有 {len(thoughts)} 条想法，不足 {READING_CARD_MIN_THOUGHTS} 条，暂不生成读书卡。"
            )
        if not thoughts:
            raise ValueError(f"《{clean_book}》暂无想法记录。")

        meta = self.get_book_meta(clean_book) or {}
        author = (meta.get("author") or "").strip()
        finished_date = (meta.get("finished_date") or "").strip()
        summary = (meta.get("summary") or "").strip()

        filename = f"读书_{sanitize_book_filename(clean_book)}.md"

        lines: list[str] = [
            "---",
            f"书名: {clean_book}",
            f"作者: {author}",
            f"读完日期: {finished_date}",
            f"想法数: {len(thoughts)}",
            "标签: #读书卡 #洞见",
            "---",
            f"# 📚 《{clean_book}》",
            "",
            f"- **书名**：{clean_book}",
            f"- **作者**：{author}",
            f"- **读完日期**：{finished_date}",
            "",
            "## 💭 想法列表",
            "",
        ]

        for idx, item in enumerate(thoughts, 1):
            date_part = (item.get("created_at") or "")[:10]
            chapter = (item.get("chapter") or "").strip()
            heading_parts = [p for p in (date_part, chapter) if p]
            heading_suffix = f" {' · '.join(heading_parts)}" if heading_parts else ""
            lines.append(f"### {idx}.{heading_suffix}")
            lines.append(item["thought"].strip())
            quote = (item.get("quote") or "").strip()
            if quote:
                lines.append("")
                for q_line in quote.splitlines():
                    lines.append(f"> {q_line}")
            lines.append("")

        lines.append("## 📝 总复盘")
        lines.append("")
        if summary:
            lines.append(summary)
            lines.append("")

        return filename, "\n".join(lines)

    def pick_weekly_review_thought(
        self,
        now: datetime.datetime | None = None,
        cooldown_days: int = REVIEW_COOLDOWN_DAYS,
        mark_shown: bool = True,
        rng: random.Random | None = None,
    ) -> dict[str, Any] | None:
        """Pick one random thought not shown/reviewed within `cooldown_days` (default 28 = 4 weeks)."""
        current = now.astimezone(SG_TZ) if now else now_sg()
        cutoff = current - datetime.timedelta(days=cooldown_days)

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, book, chapter, thought, quote, created_at,
                       last_reviewed_at, last_review_status
                FROM reading_thoughts
                ORDER BY id ASC
                """
            ).fetchall()

        eligible: list[dict[str, Any]] = []
        for r in rows:
            last_raw = r["last_reviewed_at"]
            if not last_raw:
                eligible.append(dict(r))
                continue
            try:
                last_dt = datetime.datetime.fromisoformat(last_raw)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=SG_TZ)
                if last_dt <= cutoff:
                    eligible.append(dict(r))
            except Exception:
                eligible.append(dict(r))

        if not eligible:
            return None

        chooser = rng if rng is not None else random
        picked = chooser.choice(eligible)
        if mark_shown:
            self.mark_thought_shown(picked["id"], now=current)
            picked["last_reviewed_at"] = current.isoformat()
        return picked

    def mark_thought_shown(
        self,
        thought_id: int,
        now: datetime.datetime | None = None,
    ) -> None:
        """Record that a thought was shown in a weekly summary (starts the 4-week non-repeat cooldown)."""
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE reading_thoughts SET last_reviewed_at = ? WHERE id = ?",
                (ts, int(thought_id)),
            )

    def record_review_response(
        self,
        thought_id: int,
        status: str,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any] | None:
        """Record user's weekly review button click ('used' | 'not_used' | 'skipped')."""
        if status not in VALID_REVIEW_STATUSES:
            raise ValueError(f"Invalid review status: {status}")
        ts = (now.astimezone(SG_TZ) if now else now_sg()).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE reading_thoughts
                SET last_reviewed_at = ?, last_review_status = ?
                WHERE id = ?
                """,
                (ts, status, int(thought_id)),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                """
                SELECT id, book, chapter, thought, quote, created_at,
                       last_reviewed_at, last_review_status
                FROM reading_thoughts
                WHERE id = ?
                """,
                (int(thought_id),),
            ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Initial seed data: 《允许一切发生：过不紧绷松弛的人生》 (13 thoughts + verbatim summary)
# ---------------------------------------------------------------------------
SEED_BOOK_TITLE = "允许一切发生：过不紧绷松弛的人生"
SEED_BOOK_AUTHOR = "李梦霁"
SEED_BOOK_FINISHED_DATE = "2026-12-19"
SEED_BOOK_SUMMARY = (
    "《允许一切发生》读后一页：你带走的不是松弛感口号，是三件具体的事："
    "一是幸福自己定义，家人平安、两点一线安稳就够；"
    "二是想太多是你的主要内耗来源，解法是写下来、一次只做一件事、慢下来等；"
    "三是决断力从小事练，先为小事做决定，试出来才知道对不对。"
    "这三件你这周都在实践：读书打卡、欣儿一点一点试、系统该停的停。"
)

SEED_THOUGHTS_1217: list[dict[str, str]] = [
    {
        "created_at": "2026-12-17",
        "chapter": "",
        "thought": "幸福感是自己的事，别人定义的幸福不一定是我的。我的幸福感是家人平安；每天两点一线的生活也没什么不好，至少是安稳的。",
        "quote": '幸福是高度个性化的，每个人都值得拥有一种被自我定义的幸福，这幸福有其独特性与创造性，不能用某种"标准"来衡量。',
    },
    {
        "created_at": "2026-12-17",
        "chapter": "",
        "thought": "就是活在当下吧。",
        "quote": "永远珍视自己，永远善待自己。",
    },
]

SEED_THOUGHTS_1219: list[dict[str, str]] = [
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "慢下来，说不定有更好的解决方法。",
        "quote": "许多事在当下本来就没有解决方法，抱怨和狂躁都无济于事，急没有用，只能等。等，不是消极怠工，是内心的相信和安宁。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "活在当下，不必奢求过多。",
        "quote": "从生到死，不过百年，何必为琐屑的小事伤心烦恼，为旁人的眼光坐立难安。无须为名为利奔命挣扎，更不必放弃心底的热望。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "还没遇到，可能在等一个更好的。",
        "quote": "如果有幸遇见情之所钟的人、事、物，请不要轻易放弃。珍惜所得。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "我觉得我会想太多到睡不着吧。别光反省光想，还是写下来更好。",
        "quote": "睡觉前花10分钟自我反省，回顾今天，总结今天，用自省把自己变得更加理智成熟。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "我也不知道自己快不快乐，反正保持中等、普通，能保持这样就很好了。",
        "quote": "让自己快乐是一种高级的能力，我想你也值得拥有。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "一次做太多事情反而没有办法把事情做到最好。",
        "quote": "当代年轻人普遍焦虑，应该学会减压。减压就是减事，一次只做一件事，不无限制地堆积，只把这件事做到极致。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "我就是想太多，提前吃屎，提前焦虑。",
        "quote": "很多时候，我们不开心，都是因为无法活在当下，装着太多心事，要么焦虑未来，要么后悔过去，而许多困扰，皆因想得太多，做得太少。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "在如此艰难的生活依然找到那一丝丝的快乐，很认同这个观点。",
        "quote": "在艰难的岁月里淘到快乐，就是我们平凡人的惊天动地，是我们看清世界的真相之后，依然热爱生活的英雄主义。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "以前不敢跟自己的内心，因为害怕不知道是不是对的。但是事物绝对都是试出来的。",
        "quote": "不要被他人意见所左右，最重要的是敢于跟从你的内心和直觉。它们知道你真正想成为谁，其他的都不重要。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "什么时候开始都可以，重要是要开始去做。",
        "quote": "人生没有太晚的开始，怕的是永不开始。",
    },
    {
        "created_at": "2026-12-19",
        "chapter": "",
        "thought": "现在开始为小事做决定。",
        "quote": '小事"随便"，大事就失去了决断的能力，放弃每一次选择，人生就只剩下"命定"。',
    },
]


def build_seed_weread_export_text() -> str:
    """Construct standard WeChat Read export text containing the 11 items from 2026-12-19."""
    lines = [
        f"《{SEED_BOOK_TITLE}》",
        SEED_BOOK_AUTHOR,
        f"{len(SEED_THOUGHTS_1219)}个笔记",
        "",
    ]
    for item in SEED_THOUGHTS_1219:
        date_slash = item["created_at"].replace("-", "/")
        lines.append(f"{date_slash} 发表想法")
        lines.append(item["thought"])
        lines.append(f"原文：{item['quote']}")
        lines.append("")
    lines.append("-- 来自微信读书")
    return "\n".join(lines)


def import_seed_book(
    store: ReadingThoughtStore,
    weread_export_text: str | None = None,
) -> dict[str, Any]:
    """Import the 11 WeChat Read items + 2 extra 2026-12-17 items + verbatim summary idempotently."""
    raw_export = weread_export_text if weread_export_text is not None else build_seed_weread_export_text()
    res_export = store.ingest_weread_export(raw_export)
    res_extra = store.add_thoughts(
        book=SEED_BOOK_TITLE,
        items=SEED_THOUGHTS_1217,
        author=SEED_BOOK_AUTHOR,
        finished_date=SEED_BOOK_FINISHED_DATE,
        summary=SEED_BOOK_SUMMARY,
        overwrite_meta=True,
    )
    return {
        "export_result": res_export,
        "extra_result": res_extra,
        "book": SEED_BOOK_TITLE,
        "total": res_extra["total"],
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Reading thoughts seed & verification CLI")
    parser.add_argument("--db", default=None, help="Path to habit.db (default: lightsail_bot/habit.db)")
    parser.add_argument("--export-file", default=None, help="Optional raw WeChat Read export text file")
    parser.add_argument("--seed", action="store_true", help="Import initial 13 seed thoughts + verbatim summary")
    parser.add_argument("--sync-card", action="store_true", help="Generate & sync Obsidian reading card for seed book")
    parser.add_argument("--base-path", default=None, help="Obsidian base path override for --sync-card")
    parser.add_argument("--preview-weekly", action="store_true", help="Print weekly summary preview (read-only)")
    args = parser.parse_args()

    store = ReadingThoughtStore(args.db)

    if args.seed:
        raw_text = None
        if args.export_file:
            with open(args.export_file, "r", encoding="utf-8") as f:
                raw_text = f.read()
        result = import_seed_book(store, weread_export_text=raw_text)
        print(
            f"[SEED] export_added={result['export_result']['added']} "
            f"(skipped={result['export_result']['skipped']}), "
            f"extra_1217_added={result['extra_result']['added']} "
            f"(skipped={result['extra_result']['skipped']}), "
            f"total={result['total']} book={result['book']}"
        )

    if args.sync_card:
        filename, md = store.render_reading_card(SEED_BOOK_TITLE, require_min_thoughts=True)
        if args.base_path:
            dest_path = get_reading_card_path(args.base_path, SEED_BOOK_TITLE)
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "w", encoding="utf-8") as f:
                f.write(md)
            store.mark_card_synced(SEED_BOOK_TITLE)
            print(f"[CARD] written locally: {dest_path}")
        else:
            import telegram_bot as tb

            dest_path, ok = tb.sync_reading_card_to_obsidian(SEED_BOOK_TITLE, store=store)
            print(f"[CARD] synced={ok} path={dest_path}")

    if args.preview_weekly:
        import telegram_bot as tb

        preview = tb.preview_weekly_summary(store=store)
        print("===== WEEKLY SUMMARY PREVIEW =====")
        print(preview["text"])
        print("===== BUTTONS =====")
        for row in preview["buttons"]:
            print(" | ".join(row))
