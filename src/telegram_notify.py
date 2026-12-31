"""Direct Telegram notification for newly generated knowledge cards (Phase 2.5).

Decouples mobile delivery from Google Drive sync:
- Vault copy is saved as usual.
- Summary + .md attachment is pushed directly via Telegram Bot API.
- Shared SQLite deduplication table `pushed_cards` guarantees each card is pushed at most once
  across generation hooks, Watchdog fallback, and pipeline polling fallback.
- Rate limit: at most 3 individual pushes per 10-minute window; overflow is batched into 1 list message.
- Never raises into the pipeline: all failures are logged only.
"""

from __future__ import annotations

import ast
import datetime
import difflib
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from typing import Any

import requests

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

try:
    from config import SKILLS_DIR, env_bool
except ImportError:
    from src.config import SKILLS_DIR, env_bool

try:
    from aura_memory.config import AURA_DB_PATH
except ImportError:
    from src.aura_memory.config import AURA_DB_PATH

logger = logging.getLogger(__name__)

TELEGRAM_MAX_LEN = 4096
CARD_PUSH_MAX_LEN = 800
RATE_LIMIT_WINDOW_SEC = 600  # 10 minutes
RATE_LIMIT_MAX_SINGLE = 3
QUIET_HOURS_START = 23  # 23:00 Asia/Singapore
QUIET_HOURS_END = 7     # 07:00 Asia/Singapore
DEDUP_WINDOW_HOURS = 24
BODY_SIMILARITY_THRESHOLD = 0.78

_rate_lock = threading.Lock()
_recent_push_timestamps: list[float] = []


def get_sg_tz() -> datetime.tzinfo:
    if ZoneInfo is not None:
        try:
            return ZoneInfo("Asia/Singapore")
        except ZoneInfoNotFoundError:
            pass
    return datetime.timezone(datetime.timedelta(hours=8))


SG_TZ = get_sg_tz()


def now_sg() -> datetime.datetime:
    return datetime.datetime.now(SG_TZ)


def is_quiet_hours(now: datetime.datetime | None = None) -> bool:
    """Return True during 23:00-07:00 Asia/Singapore quiet window."""
    current = now.astimezone(SG_TZ) if now is not None else now_sg()
    return current.hour >= QUIET_HOURS_START or current.hour < QUIET_HOURS_END


def _norm_path(file_path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(file_path)))


def normalize_card_body(content: str) -> str:
    """Normalize card markdown body by stripping frontmatter, H1 title, and formatting noise."""
    if not content:
        return ""
    body = re.sub(r"^---\s*\n.*?\n---\s*\n?", "", content, count=1, flags=re.DOTALL)
    # Strip H1 heading lines so same-topic cards with different titles normalize identically
    lines = [ln for ln in body.splitlines() if not re.match(r"^\s*#\s+", ln)]
    text = "\n".join(lines).lower()
    # Keep CJK characters, ASCII alphanumerics only for robust comparison
    text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", text)
    return text


def compute_content_hash(content: str) -> str:
    """Hash normalized card body (falls back to full content for tiny stub files)."""
    norm_body = normalize_card_body(content)
    basis = norm_body if len(norm_body) >= 20 else (content or "")
    return hashlib.sha256(basis.encode("utf-8", errors="ignore")).hexdigest()


_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "vd_source", "share_source", "from", "isappinstalled", "s", "t",
}


def normalize_source_url(url: str | None) -> str:
    """Normalize a source URL for deduplication (lowercase host, strip tracking params & trailing slash)."""
    raw = (url or "").strip().strip("<>\"'()[]")
    if not raw or not raw.startswith(("http://", "https://")):
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        path = parsed.path.rstrip("/")
        if parsed.query:
            pairs = [
                (k, v)
                for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
                if k.lower() not in _TRACKING_PARAMS
            ]
            query = urllib.parse.urlencode(sorted(pairs))
        else:
            query = ""
        return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))
    except Exception:
        return raw.rstrip("/")


def extract_source_url(content: str, card_data: dict[str, Any] | None = None) -> str:
    """Extract and normalize source_url from card_data or card markdown content."""
    if card_data:
        for key in ("source_url", "url", "source"):
            val = card_data.get(key)
            if isinstance(val, str) and val.strip().startswith(("http://", "https://")):
                return normalize_source_url(val)
    if content:
        m = re.search(r"(?:source_url|来源链接|原文链接|url)\s*[:：]\s*(https?://[^\s)\]>'\"]+)", content, re.IGNORECASE)
        if m:
            return normalize_source_url(m.group(1))
        m2 = re.search(r"https?://[^\s)\]>'\"]+", content)
        if m2:
            return normalize_source_url(m2.group(0))
    return ""


def is_highly_similar_body(norm_a: str, norm_b: str, threshold: float = BODY_SIMILARITY_THRESHOLD) -> bool:
    """Return True if two normalized card bodies are highly similar."""
    if len(norm_a) < 40 or len(norm_b) < 40:
        return False
    a = norm_a[:2000]
    b = norm_b[:2000]
    if a == b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= threshold


def compute_card_id(file_path: str) -> str:
    """Short stable 12-char id for Telegram callback_data (always well under 64-byte limit)."""
    return hashlib.md5(_norm_path(file_path).encode("utf-8")).hexdigest()[:12]


class PushedCardStore:
    """SQLite dedup store for pushed knowledge cards."""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or AURA_DB_PATH
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pushed_cards (
                    file_path    TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    pushed_at    TEXT NOT NULL,
                    card_id      TEXT NOT NULL DEFAULT '',
                    title        TEXT NOT NULL DEFAULT '',
                    raw_path     TEXT NOT NULL DEFAULT '',
                    source_url   TEXT NOT NULL DEFAULT '',
                    norm_body    TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deferred_cards (
                    file_path    TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    source_url   TEXT NOT NULL DEFAULT '',
                    norm_body    TEXT NOT NULL DEFAULT '',
                    card_id      TEXT NOT NULL DEFAULT '',
                    title        TEXT NOT NULL DEFAULT '',
                    raw_path     TEXT NOT NULL DEFAULT '',
                    deferred_at  TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(pushed_cards)").fetchall()
            }
            if "card_id" not in cols:
                conn.execute("ALTER TABLE pushed_cards ADD COLUMN card_id TEXT NOT NULL DEFAULT ''")
            if "title" not in cols:
                conn.execute("ALTER TABLE pushed_cards ADD COLUMN title TEXT NOT NULL DEFAULT ''")
            if "raw_path" not in cols:
                conn.execute("ALTER TABLE pushed_cards ADD COLUMN raw_path TEXT NOT NULL DEFAULT ''")
            if "source_url" not in cols:
                conn.execute("ALTER TABLE pushed_cards ADD COLUMN source_url TEXT NOT NULL DEFAULT ''")
            if "norm_body" not in cols:
                conn.execute("ALTER TABLE pushed_cards ADD COLUMN norm_body TEXT NOT NULL DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pushed_cards_card_id ON pushed_cards(card_id)")

            # Enforce uniqueness on normalized content_hash and source_url (safe fallback if legacy DB has pre-existing dups)
            try:
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_pushed_cards_content_hash_unique
                    ON pushed_cards(content_hash)
                    WHERE content_hash NOT IN ('', 'seed', 'auto-skipped')
                      AND content_hash NOT LIKE 'dup:%'
                    """
                )
            except sqlite3.IntegrityError:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_pushed_cards_content_hash ON pushed_cards(content_hash)")
            try:
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_pushed_cards_source_url_unique
                    ON pushed_cards(source_url)
                    WHERE source_url != ''
                    """
                )
            except sqlite3.IntegrityError:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_pushed_cards_source_url ON pushed_cards(source_url)")

    def count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM pushed_cards").fetchone()
        return int(row["cnt"]) if row else 0

    def find_by_source_url(self, url: str) -> dict[str, Any] | None:
        """Look up an already pushed (or deferred) card by normalized source URL."""
        norm_url = normalize_source_url(url)
        if not norm_url:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT file_path, raw_path, card_id, title, source_url, pushed_at
                FROM pushed_cards
                WHERE source_url = ?
                LIMIT 1
                """,
                (norm_url,),
            ).fetchone()
            if row:
                return dict(row)
            drow = conn.execute(
                """
                SELECT file_path, raw_path, card_id, title, source_url, deferred_at AS pushed_at
                FROM deferred_cards
                WHERE source_url = ?
                LIMIT 1
                """,
                (norm_url,),
            ).fetchone()
            if drow:
                return dict(drow)
        return None

    def is_pushed(self, file_path: str) -> bool:
        norm = _norm_path(file_path)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM pushed_cards WHERE file_path = ?",
                (norm,),
            ).fetchone()
        return row is not None

    def find_duplicate_reason(
        self,
        file_path: str,
        content_hash: str,
        source_url: str = "",
        norm_body: str = "",
        now: datetime.datetime | None = None,
        window_hours: int = DEDUP_WINDOW_HOURS,
    ) -> str | None:
        """Check if card duplicates an existing pushed card by path, content_hash, source_url, or 24h body similarity."""
        norm = _norm_path(file_path)
        current = now.astimezone(SG_TZ) if now is not None else now_sg()
        cutoff = current - datetime.timedelta(hours=window_hours)

        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM pushed_cards WHERE file_path = ?", (norm,)).fetchone():
                return "file_path"

            if content_hash and content_hash not in ("seed", "auto-skipped") and not content_hash.startswith("dup:"):
                row = conn.execute(
                    "SELECT pushed_at FROM pushed_cards WHERE content_hash = ? LIMIT 1",
                    (content_hash,),
                ).fetchone()
                if row:
                    return "content_hash"

            if source_url:
                row = conn.execute(
                    "SELECT pushed_at FROM pushed_cards WHERE source_url = ? LIMIT 1",
                    (source_url,),
                ).fetchone()
                if row:
                    return "source_url"

            if len(norm_body) >= 40:
                rows = conn.execute(
                    "SELECT pushed_at, norm_body FROM pushed_cards WHERE norm_body != '' ORDER BY pushed_at DESC LIMIT 200"
                ).fetchall()
                for r in rows:
                    try:
                        p_dt = datetime.datetime.fromisoformat(r["pushed_at"])
                        if p_dt.tzinfo is None:
                            p_dt = p_dt.replace(tzinfo=SG_TZ)
                        if p_dt < cutoff:
                            continue
                    except Exception:
                        pass
                    if is_highly_similar_body(norm_body, r["norm_body"]):
                        return "similar_body_24h"
        return None

    def mark_pushed(
        self,
        file_path: str,
        content_hash: str,
        card_id: str | None = None,
        title: str | None = None,
        source_url: str = "",
        norm_body: str = "",
        now: datetime.datetime | None = None,
    ) -> bool:
        """Atomically record file_path (plus content_hash, source_url, norm_body, card_id, title, raw_path) as pushed.

        Returns True if newly inserted, False if already existed or violated uniqueness constraint.
        """
        norm = _norm_path(file_path)
        raw_abs = os.path.abspath(file_path)
        cid = card_id or compute_card_id(file_path)
        card_title = (title or os.path.splitext(os.path.basename(raw_abs))[0]).strip()
        now_iso = (now.astimezone(SG_TZ) if now is not None else now_sg()).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO pushed_cards (
                    file_path, content_hash, pushed_at, card_id, title, raw_path, source_url, norm_body
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (norm, content_hash, now_iso, cid, card_title, raw_abs, source_url or "", (norm_body or "")[:2000]),
            )
        return cur.rowcount == 1

    def mark_duplicate_skipped(
        self,
        file_path: str,
        reason: str,
        card_id: str | None = None,
        title: str | None = None,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Record a duplicate card path as handled without colliding on unique content_hash/source_url."""
        cid = card_id or compute_card_id(file_path)
        return self.mark_pushed(
            file_path=file_path,
            content_hash=f"dup:{reason}:{cid}",
            card_id=cid,
            title=title,
            source_url="",
            norm_body="",
            now=now,
        )

    def defer_card(
        self,
        file_path: str,
        content_hash: str,
        source_url: str = "",
        norm_body: str = "",
        card_id: str | None = None,
        title: str | None = None,
        now: datetime.datetime | None = None,
    ) -> bool:
        """Queue a card created during quiet hours (23:00-07:00 SGT) for merged push after 07:00."""
        norm = _norm_path(file_path)
        raw_abs = os.path.abspath(file_path)
        cid = card_id or compute_card_id(file_path)
        card_title = (title or os.path.splitext(os.path.basename(raw_abs))[0]).strip()
        now_iso = (now.astimezone(SG_TZ) if now is not None else now_sg()).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO deferred_cards (
                    file_path, content_hash, source_url, norm_body, card_id, title, raw_path, deferred_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (norm, content_hash, source_url or "", (norm_body or "")[:2000], cid, card_title, raw_abs, now_iso),
            )
        return cur.rowcount == 1

    def get_deferred_cards(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT file_path, content_hash, source_url, norm_body, card_id, title, raw_path, deferred_at
                FROM deferred_cards
                ORDER BY deferred_at ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_deferred_cards(self, file_paths: list[str] | None = None) -> None:
        with self._connect() as conn:
            if file_paths is None:
                conn.execute("DELETE FROM deferred_cards")
            else:
                for fp in file_paths:
                    conn.execute("DELETE FROM deferred_cards WHERE file_path = ?", (fp,))

    def lookup_path_by_card_id(self, card_id: str) -> str | None:
        """Look up the recorded real file path for a card_id."""
        cid = (card_id or "").strip()
        if not cid:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT raw_path, file_path FROM pushed_cards WHERE card_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
        if not row:
            return None
        return row["raw_path"] or row["file_path"]

    def seed_existing_cards(self, skills_dir: str | None = None) -> int:
        """Seed all existing .md cards in skills_dir into pushed_cards to prevent first-deploy flood."""
        target_dir = skills_dir or SKILLS_DIR
        if not target_dir or not os.path.isdir(target_dir):
            return 0
        seeded = 0
        now_iso = datetime.datetime.now().isoformat()
        with self._connect() as conn:
            for root, _, files in os.walk(target_dir):
                for fname in files:
                    if not fname.endswith(".md"):
                        continue
                    fpath = os.path.join(root, fname)
                    norm = _norm_path(fpath)
                    try:
                        with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                            chash = compute_content_hash(f.read())
                    except Exception:
                        chash = "seed"
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO pushed_cards (file_path, content_hash, pushed_at)
                        VALUES (?, ?, ?)
                        """,
                        (norm, chash, now_iso),
                    )
                    if cur.rowcount == 1:
                        seeded += 1
        if seeded:
            logger.info(f"Seeded {seeded} existing cards into pushed_cards (first-deploy flood protection).")
        return seeded


def _extract_card_summary_from_file(file_path: str) -> dict[str, str]:
    """Best-effort extraction of title, category, core_concepts, action_sop from a markdown card."""
    title = os.path.splitext(os.path.basename(file_path))[0]
    category = "知识卡片"
    core_concepts = ""
    action_sop = ""
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        cat_match = re.search(r"(?:领域分类|分类|category)\s*[:：]\s*(.+)", text)
        if cat_match:
            category = cat_match.group(1).strip().strip("'\"")
        # Look for core concepts section or first bullet/blockquote
        concept_match = re.search(
            r"(?:核心概念|核心原理|一句话|Core Concept)[^\n]*\n+([^\n#]+)", text, re.IGNORECASE
        )
        if concept_match:
            core_concepts = concept_match.group(1).strip().lstrip("> -*")
        sop_match = re.search(
            r"(?:行动指南|落地动作|SOP|If-Then|可执行)[^\n]*\n+((?:[^\n#]+\n?){1,4})",
            text,
            re.IGNORECASE,
        )
        if sop_match:
            action_sop = sop_match.group(1).strip()
    except Exception as e:
        logger.debug(f"Could not parse summary from {file_path}: {e}")
    return {
        "title": title,
        "category": category,
        "core_concepts": core_concepts,
        "action_sop": action_sop,
    }


def _truncate_lines(text: str, max_lines: int = 3, max_chars: int = 260) -> str:
    if not text:
        return ""
    lines = [ln.strip() for ln in str(text).splitlines() if ln.strip()]
    joined = "\n".join(lines[:max_lines])
    if len(joined) > max_chars:
        joined = joined[: max_chars - 1] + "…"
    return joined


def _one_sentence(text: str, max_chars: int = 160) -> str:
    if not text:
        return ""
    clean = " ".join(str(text).split())
    if len(clean) > max_chars:
        return clean[: max_chars - 1] + "…"
    return clean


def _parse_structured_value(value: Any) -> Any:
    """Parse stringified Python dict/list via ast.literal_eval; return original on failure."""
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return value
    if not isinstance(value, str):
        return str(value)
    s = value.strip()
    if not s:
        return ""
    if (s.startswith("{") and "}" in s) or (s.startswith("[") and "]" in s):
        try:
            parsed = ast.literal_eval(s)
            if isinstance(parsed, (dict, list, tuple)):
                return parsed
        except (ValueError, SyntaxError):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except Exception:
                pass
    return s


def _sanitize_unparsed_text(text: str, max_chars: int = 260) -> str:
    """Fallback plain-text sanitizer when ast.literal_eval fails on malformed dict strings."""
    cleaned = re.sub(r"['\"]?timestamp['\"]?\s*:\s*[^,}\]]*,?\s*", "", text, flags=re.IGNORECASE)
    cleaned = cleaned.replace("{'", "").replace('{"', "").replace("'}", "").replace('"}', "")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 1] + "…"
    return cleaned


def _format_concept_item(item: Any) -> str:
    parsed = _parse_structured_value(item)
    if isinstance(parsed, dict):
        name = str(parsed.get("concept") or parsed.get("title") or parsed.get("name") or "").strip()
        explanation = str(
            parsed.get("explanation") or parsed.get("summary") or parsed.get("content") or parsed.get("description") or ""
        ).strip()
        if name and explanation:
            return f"{name}：{explanation}"
        if name or explanation:
            return name or explanation
        parts = [
            str(v).strip()
            for k, v in parsed.items()
            if str(k).lower() != "timestamp" and v is not None and str(v).strip()
        ]
        return "；".join(parts)
    if isinstance(parsed, (list, tuple)):
        sub = [_format_concept_item(x) for x in parsed]
        return "；".join(x for x in sub if x)
    text = str(parsed).strip()
    if "{'" in text or '{"' in text or "timestamp" in text.lower():
        return _sanitize_unparsed_text(text)
    return " ".join(text.split())


def _render_core_concepts(value: Any, max_items: int = 3, max_chars: int = 320) -> str:
    parsed = _parse_structured_value(value)
    if isinstance(parsed, (list, tuple)):
        items = [_format_concept_item(x) for x in parsed]
        items = [x for x in items if x][:max_items]
        joined = "\n".join(f"• {x}" for x in items) if len(items) > 1 else (items[0] if items else "")
    elif isinstance(parsed, dict):
        joined = _format_concept_item(parsed)
    else:
        raw = str(parsed).strip()
        if "{'" in raw or '{"' in raw or "timestamp" in raw.lower():
            joined = _sanitize_unparsed_text(raw, max_chars=max_chars)
        else:
            joined = " ".join(raw.split())
    if len(joined) > max_chars:
        return joined[: max_chars - 1] + "…"
    return joined


def _render_action_sop(value: Any, max_lines: int = 4, max_chars: int = 320) -> str:
    parsed = _parse_structured_value(value)
    lines: list[str] = []
    if isinstance(parsed, dict):
        if_trigger = str(parsed.get("if_trigger") or "").strip()
        then_steps = parsed.get("then_checklist")
        else_fallback = str(parsed.get("else_fallback") or "").strip()
        if if_trigger or then_steps or else_fallback:
            if if_trigger:
                lines.append(f"IF：{if_trigger}")
            if isinstance(then_steps, (list, tuple)):
                for step in then_steps[:3]:
                    s = _format_concept_item(step)
                    if s:
                        lines.append(f"• {s}")
            elif isinstance(then_steps, str) and then_steps.strip():
                lines.append(f"THEN：{then_steps.strip()}")
            if else_fallback:
                lines.append(f"ELSE：{else_fallback}")
        else:
            for k, v in parsed.items():
                if str(k).lower() == "timestamp":
                    continue
                rendered = _format_concept_item(v)
                if rendered:
                    lines.append(f"{k}：{rendered}")
    elif isinstance(parsed, (list, tuple)):
        for item in parsed:
            rendered = _format_concept_item(item)
            if rendered:
                lines.append(f"• {rendered}")
    else:
        raw = str(parsed).strip()
        if "{'" in raw or '{"' in raw or "timestamp" in raw.lower():
            raw = _sanitize_unparsed_text(raw, max_chars=max_chars)
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]

    joined = "\n".join(lines[:max_lines])
    if len(joined) > max_chars:
        joined = joined[: max_chars - 1] + "…"
    return joined


def build_card_push_message(file_path: str, card_data: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """Format the mobile summary message + inline keyboard markup (<= 800 chars, plain text)."""
    if not card_data:
        info: dict[str, Any] = _extract_card_summary_from_file(file_path)
    else:
        info = {
            "title": str(card_data.get("title") or os.path.splitext(os.path.basename(file_path))[0]).strip(),
            "category": str(card_data.get("category") or "知识卡片").strip(),
            "core_concepts": card_data.get("core_concepts") if card_data.get("core_concepts") is not None else (card_data.get("summary") or ""),
            "action_sop": card_data.get("action_sop") if card_data.get("action_sop") is not None else (card_data.get("if_then") or ""),
        }

    title = info["title"]
    category = info["category"] or "知识卡片"
    concept_text = _render_core_concepts(info["core_concepts"]) or "已入库，点击下方查看全文。"
    sop_lines = _render_action_sop(info["action_sop"], max_lines=4)

    lines = [
        f"🆕 新卡片 · {category}",
        f"《{title}》",
        f"💡 {concept_text}",
    ]
    if sop_lines:
        lines.append(f"🛠️ {sop_lines}")

    text = "\n".join(lines)
    if len(text) > CARD_PUSH_MAX_LEN:
        text = text[: CARD_PUSH_MAX_LEN - 1] + "…"

    cid = compute_card_id(file_path)
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "👍 读过了", "callback_data": f"card:read:{cid}"},
                {"text": "📄 看全文", "callback_data": f"card:full:{cid}"},
                {"text": "💭 出道题考我", "callback_data": f"card:quiz:{cid}"},
            ]
        ]
    }
    return text, reply_markup


def _send_telegram_message(token: str, chat_id: str, text: str, reply_markup: dict | None = None) -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = requests.post(url, json=payload, timeout=15)
    if resp.status_code != 200:
        logger.error(f"Telegram sendMessage failed ({resp.status_code}): {resp.text[:200]}")
        return False
    return True


def _send_telegram_document(token: str, chat_id: str, file_path: str, caption: str = "") -> bool:
    if not file_path or not os.path.exists(file_path):
        return False
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    params: dict[str, Any] = {"chat_id": chat_id}
    if caption:
        params["caption"] = caption[:1000]
    with open(file_path, "rb") as f:
        files = {"document": (os.path.basename(file_path), f)}
        resp = requests.post(url, params=params, files=files, timeout=30)
    if resp.status_code != 200:
        logger.error(f"Telegram sendDocument failed ({resp.status_code}): {resp.text[:200]}")
        return False
    return True


def _can_send_single_now(now_ts: float | None = None) -> bool:
    ts = now_ts if now_ts is not None else time.time()
    with _rate_lock:
        cutoff = ts - RATE_LIMIT_WINDOW_SEC
        _recent_push_timestamps[:] = [t for t in _recent_push_timestamps if t >= cutoff]
        if len(_recent_push_timestamps) < RATE_LIMIT_MAX_SINGLE:
            _recent_push_timestamps.append(ts)
            return True
        return False


def reset_rate_limiter() -> None:
    """Reset in-memory rate limit window (for testing)."""
    with _rate_lock:
        _recent_push_timestamps.clear()


def _should_push_for_source(source: str) -> bool:
    if source == "user_direct":
        return True
    if not env_bool("PUSH_NEW_CARD", True):
        return False
    if source == "auto" and not env_bool("PUSH_NEW_CARD_AUTO", False):
        return False
    return True


def _is_auto_generated_card(file_path: str) -> bool:
    """Detect system auto-generated cards (merged/RSS/auto-tagged) so watcher/poll won't spam them."""
    base = os.path.basename(file_path)
    if base.startswith("[已合并]") or "技能合并" in base:
        return True
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            head = f.read(600)
        if any(marker in head for marker in ("来源: auto", "来源: RSS", "#自动生成", "#技能合并")):
            return True
    except Exception:
        pass
    return False


def verify_card_persisted(file_path: str) -> bool:
    """Verify the card file physically exists, is non-empty, and (when configured) synced to Drive.

    Prevents pushing Telegram summaries for cards whose full text cannot be opened.
    """
    if not file_path or not os.path.isfile(file_path):
        logger.warning(f"Skipping card push: file does not exist on disk: {file_path}")
        return False
    try:
        if os.path.getsize(file_path) <= 0:
            logger.warning(f"Skipping card push: file is empty (0 bytes): {file_path}")
            return False
    except OSError as e:
        logger.warning(f"Skipping card push: cannot stat file {file_path}: {e}")
        return False

    # Optional cloud sync check on Linux rclone/FUSE setups (VERIFY_CARD_SYNC_BEFORE_PUSH=true)
    if env_bool("VERIFY_CARD_SYNC_BEFORE_PUSH", False) and file_path.startswith("/mnt/gdrive/"):
        rel = os.path.relpath(file_path, "/mnt/gdrive").replace("\\", "/")
        folder_id = os.getenv("OBSIDIAN_FOLDER_ID", "").strip()
        if folder_id and rel.startswith("Obsidian/"):
            rel = rel[len("Obsidian/"):]
        remote = f"gdrive:{rel}"
        try:
            proc = subprocess.run(
                ["rclone", "lsf", remote],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                logger.warning(
                    f"Skipping card push: file not yet confirmed on Drive ({remote}, rc={proc.returncode})"
                )
                return False
        except Exception as e:
            logger.warning(f"Skipping card push: rclone sync verification failed for {remote}: {e}")
            return False

    return True


def lookup_card_path(card_id: str, db_path: str | None = None) -> str | None:
    """Resolve a card_id to its recorded real file path in pushed_cards."""
    try:
        return PushedCardStore(db_path).lookup_path_by_card_id(card_id)
    except Exception as e:
        logger.debug(f"lookup_card_path failed for {card_id}: {e}")
        return None


def flush_deferred_cards(
    store: PushedCardStore | None = None,
    now: datetime.datetime | None = None,
) -> int:
    """Flush cards deferred during quiet hours (23:00-07:00 SGT) as 1 merged Telegram message after 07:00."""
    current = now.astimezone(SG_TZ) if now is not None else now_sg()
    if is_quiet_hours(current):
        return 0

    card_store = store or PushedCardStore()
    deferred = card_store.get_deferred_cards()
    if not deferred:
        return 0

    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return 0

    to_push: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    seen_urls: set[str] = set()
    seen_bodies: list[str] = []
    to_clear: list[str] = []

    for item in deferred:
        fp_norm = item["file_path"]
        raw_path = item["raw_path"] or fp_norm
        chash = item["content_hash"]
        surl = item["source_url"]
        nbody = item["norm_body"]
        cid = item["card_id"]
        title = item["title"]

        dup_reason = card_store.find_duplicate_reason(
            raw_path, chash, source_url=surl, norm_body=nbody, now=current
        )
        if not dup_reason:
            if chash in seen_hashes:
                dup_reason = "content_hash"
            elif surl and surl in seen_urls:
                dup_reason = "source_url"
            elif any(is_highly_similar_body(nbody, prev) for prev in seen_bodies):
                dup_reason = "similar_body_24h"

        if dup_reason:
            card_store.mark_duplicate_skipped(raw_path, dup_reason, card_id=cid, title=title, now=current)
            to_clear.append(fp_norm)
            continue

        to_push.append(item)
        seen_hashes.add(chash)
        if surl:
            seen_urls.add(surl)
        if len(nbody) >= 40:
            seen_bodies.append(nbody)

    if to_clear:
        card_store.clear_deferred_cards(to_clear)

    if not to_push:
        return 0

    lines = [f"🌅 夜间静默期新入库 {len(to_push)} 张卡片（已合并推送）："]
    for item in to_push:
        lines.append(f"• 《{item['title']}》")
    if _send_telegram_message(token, chat_id, "\n".join(lines)):
        for item in to_push:
            card_store.mark_pushed(
                item["raw_path"] or item["file_path"],
                item["content_hash"],
                card_id=item["card_id"],
                title=item["title"],
                source_url=item["source_url"],
                norm_body=item["norm_body"],
                now=current,
            )
        card_store.clear_deferred_cards([item["file_path"] for item in to_push])
        return len(to_push)
    return 0


def notify_new_card(
    file_path: str,
    card_data: dict[str, Any] | None = None,
    source: str = "inbox",
    store: PushedCardStore | None = None,
    send_attachment: bool = False,
    source_url: str | None = None,
    now: datetime.datetime | None = None,
    ignore_quiet_hours: bool = False,
    bypass_rate_limit: bool = False,
    chat_id: str | int | None = None,
) -> bool:
    """Push a newly created card directly to Telegram (1 summary message; .md sent on '看全文' click).

    - Respects quiet hours (23:00-07:00 Asia/Singapore) unless ignore_quiet_hours=True (e.g. user-initiated URL card).
    - Deduplicates by file_path, normalized content_hash, source_url, and 24h body similarity.
    - Guaranteed never to raise exceptions into caller.
    Returns True if pushed, False if skipped/deduped/deferred/disabled/missing/failed.
    """
    try:
        if not verify_card_persisted(file_path):
            return False

        current = now.astimezone(SG_TZ) if now is not None else now_sg()

        effective_source = source
        if source in ("watcher", "poll") and _is_auto_generated_card(file_path):
            effective_source = "auto"

        card_store = store or PushedCardStore()
        title = (card_data or {}).get("title") or os.path.splitext(os.path.basename(file_path))[0]
        cid = compute_card_id(file_path)

        if not _should_push_for_source(effective_source):
            if effective_source == "auto" and not card_store.is_pushed(file_path):
                card_store.mark_pushed(file_path, "auto-skipped", card_id=cid, title=title, now=current)
            logger.debug(f"Card push disabled for source={effective_source}: {file_path}")
            return False

        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            raw_content = f.read()
        norm_body = normalize_card_body(raw_content)
        chash = compute_content_hash(raw_content)
        norm_url = normalize_source_url(source_url) or extract_source_url(raw_content, card_data=card_data)

        dup_reason = card_store.find_duplicate_reason(
            file_path, chash, source_url=norm_url, norm_body=norm_body, now=current
        )
        if dup_reason:
            if dup_reason != "file_path":
                logger.info(f"Skipping duplicate card push ({dup_reason}): {file_path}")
                card_store.mark_duplicate_skipped(file_path, dup_reason, card_id=cid, title=title, now=current)
            return False

        # Quiet hours (23:00-07:00 Asia/Singapore): defer without pushing unless user-initiated
        if not ignore_quiet_hours and is_quiet_hours(current):
            card_store.defer_card(
                file_path,
                chash,
                source_url=norm_url,
                norm_body=norm_body,
                card_id=cid,
                title=title,
                now=current,
            )
            logger.info(f"Quiet hours (23:00-07:00 SGT): deferred card push for 《{title}》")
            return False

        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        target_chat_id = str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if not token or not target_chat_id:
            logger.info("Skipping card push: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured.")
            return False

        if not bypass_rate_limit and not _can_send_single_now():
            ok = _send_telegram_message(
                token,
                target_chat_id,
                f"📚 10 分钟内新卡较多，已折叠通知：《{title}》已入库。",
            )
            if ok:
                card_store.mark_pushed(
                    file_path, chash, card_id=cid, title=title, source_url=norm_url, norm_body=norm_body, now=current
                )
            return ok

        text, markup = build_card_push_message(file_path, card_data=card_data)
        ok = _send_telegram_message(token, target_chat_id, text, reply_markup=markup)
        if ok:
            card_store.mark_pushed(
                file_path, chash, card_id=cid, title=title, source_url=norm_url, norm_body=norm_body, now=current
            )
            if send_attachment and os.path.exists(file_path):
                _send_telegram_document(token, target_chat_id, file_path)
        return ok
    except Exception as e:
        logger.error(f"Failed to push new card notification for {file_path}: {e}")
        return False


def notify_new_card_async(
    file_path: str,
    card_data: dict[str, Any] | None = None,
    source: str = "inbox",
    source_url: str | None = None,
) -> None:
    """Fire-and-forget threaded card push so pipeline is never blocked or broken.

    Automatically suppressed during pytest runs so unit tests never send real Telegram pushes
    or pollute the production pushed_cards table.
    """
    if os.getenv("PYTEST_CURRENT_TEST"):
        logger.debug(f"Suppressing async card push under pytest: {file_path}")
        return
    threading.Thread(
        target=notify_new_card,
        kwargs={"file_path": file_path, "card_data": card_data, "source": source, "source_url": source_url},
        daemon=True,
    ).start()


def notify_cards_batch(
    cards: list[tuple[str, dict[str, Any] | None]],
    source: str = "inbox",
    store: PushedCardStore | None = None,
    send_attachment: bool = False,
    now: datetime.datetime | None = None,
) -> dict[str, int]:
    """Push a batch of new cards with quiet-hours deferral, dedup, and anti-flood capping."""
    result = {"single": 0, "merged": 0, "skipped": 0, "deferred": 0}
    try:
        current = now.astimezone(SG_TZ) if now is not None else now_sg()

        if not _should_push_for_source(source):
            result["skipped"] = len(cards)
            return result

        card_store = store or PushedCardStore()
        fresh: list[tuple[str, dict[str, Any] | None, str, str, str, str, str]] = []
        seen_hashes: set[str] = set()
        seen_urls: set[str] = set()
        seen_bodies: list[str] = []

        for fpath, cdata in cards:
            if not verify_card_persisted(fpath):
                result["skipped"] += 1
                continue
            title = (cdata or {}).get("title") or os.path.splitext(os.path.basename(fpath))[0]
            cid = compute_card_id(fpath)
            if source in ("watcher", "poll") and _is_auto_generated_card(fpath) and not env_bool("PUSH_NEW_CARD_AUTO", False):
                if not card_store.is_pushed(fpath):
                    card_store.mark_pushed(fpath, "auto-skipped", card_id=cid, title=title, now=current)
                result["skipped"] += 1
                continue
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                raw_content = f.read()
            norm_body = normalize_card_body(raw_content)
            chash = compute_content_hash(raw_content)
            norm_url = extract_source_url(raw_content, card_data=cdata)

            dup_reason = card_store.find_duplicate_reason(
                fpath, chash, source_url=norm_url, norm_body=norm_body, now=current
            )
            if not dup_reason:
                if chash in seen_hashes:
                    dup_reason = "content_hash"
                elif norm_url and norm_url in seen_urls:
                    dup_reason = "source_url"
                elif any(is_highly_similar_body(norm_body, prev) for prev in seen_bodies):
                    dup_reason = "similar_body_24h"

            if dup_reason:
                if dup_reason != "file_path":
                    card_store.mark_duplicate_skipped(fpath, dup_reason, card_id=cid, title=title, now=current)
                result["skipped"] += 1
                continue

            seen_hashes.add(chash)
            if norm_url:
                seen_urls.add(norm_url)
            if len(norm_body) >= 40:
                seen_bodies.append(norm_body)
            fresh.append((fpath, cdata, chash, cid, title, norm_url, norm_body))

        if is_quiet_hours(current):
            for fpath, _, chash, cid, title, norm_url, norm_body in fresh:
                card_store.defer_card(
                    fpath, chash, source_url=norm_url, norm_body=norm_body, card_id=cid, title=title, now=current
                )
            result["deferred"] = len(fresh)
            return result

        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if not token or not chat_id:
            result["skipped"] += len(fresh)
            return result

        overflow_items: list[tuple[str, str, str, str, str, str]] = []
        for fpath, cdata, chash, cid, title, norm_url, norm_body in fresh:
            if _can_send_single_now():
                text, markup = build_card_push_message(fpath, card_data=cdata)
                if _send_telegram_message(token, chat_id, text, reply_markup=markup):
                    card_store.mark_pushed(
                        fpath, chash, card_id=cid, title=title, source_url=norm_url, norm_body=norm_body, now=current
                    )
                    result["single"] += 1
                    if send_attachment and os.path.exists(fpath):
                        _send_telegram_document(token, chat_id, fpath)
            else:
                overflow_items.append((fpath, chash, cid, title, norm_url, norm_body))

        if overflow_items:
            lines = [f"📚 还有 {len(overflow_items)} 张新卡片已入库（已合并防刷屏）："]
            for _, _, _, t, _, _ in overflow_items:
                lines.append(f"• 《{t}》")
            if _send_telegram_message(token, chat_id, "\n".join(lines)):
                for fpath, chash, cid, title, norm_url, norm_body in overflow_items:
                    card_store.mark_pushed(
                        fpath, chash, card_id=cid, title=title, source_url=norm_url, norm_body=norm_body, now=current
                    )
                result["merged"] = len(overflow_items)
    except Exception as e:
        logger.error(f"Batch card notification failed: {e}")
    return result


def poll_new_cards(
    skills_dir: str | None = None,
    store: PushedCardStore | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, int]:
    """Polling fallback: seeds existing cards on first deploy, flushes deferred cards after 07:00, and pushes unpushed new cards."""
    target_dir = skills_dir or SKILLS_DIR
    card_store = store or PushedCardStore()
    current = now.astimezone(SG_TZ) if now is not None else now_sg()

    if not target_dir or not os.path.isdir(target_dir):
        return {"single": 0, "merged": 0, "skipped": 0, "seeded": 0, "deferred": 0}

    if card_store.count() == 0 and not card_store.get_deferred_cards():
        seeded = card_store.seed_existing_cards(target_dir)
        return {"single": 0, "merged": 0, "skipped": 0, "seeded": seeded, "deferred": 0}

    # After 07:00 SGT, flush any cards deferred during quiet hours as 1 merged message first
    flushed = flush_deferred_cards(store=card_store, now=current)

    unpushed: list[tuple[str, dict[str, Any] | None]] = []
    for root, _, files in os.walk(target_dir):
        for fname in files:
            if not fname.endswith(".md"):
                continue
            fpath = os.path.join(root, fname)
            if not card_store.is_pushed(fpath):
                unpushed.append((fpath, None))

    if not unpushed:
        return {"single": 0, "merged": flushed, "skipped": 0, "seeded": 0, "deferred": 0}

    stats = notify_cards_batch(unpushed, source="poll", store=card_store, now=current)
    stats["merged"] += flushed
    stats["seeded"] = 0
    return stats
