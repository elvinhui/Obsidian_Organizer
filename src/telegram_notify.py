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

import datetime
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any

import requests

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
RATE_LIMIT_WINDOW_SEC = 600  # 10 minutes
RATE_LIMIT_MAX_SINGLE = 3

_rate_lock = threading.Lock()
_recent_push_timestamps: list[float] = []


def _norm_path(file_path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(file_path)))


def compute_content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8", errors="ignore")).hexdigest()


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
                    raw_path     TEXT NOT NULL DEFAULT ''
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
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pushed_cards_card_id ON pushed_cards(card_id)")

    def count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM pushed_cards").fetchone()
        return int(row["cnt"]) if row else 0

    def is_pushed(self, file_path: str) -> bool:
        norm = _norm_path(file_path)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM pushed_cards WHERE file_path = ?",
                (norm,),
            ).fetchone()
        return row is not None

    def mark_pushed(
        self,
        file_path: str,
        content_hash: str,
        card_id: str | None = None,
        title: str | None = None,
    ) -> bool:
        """Atomically record file_path (plus card_id, title, raw_path) as pushed.

        Returns True if newly inserted, False if already existed.
        """
        norm = _norm_path(file_path)
        raw_abs = os.path.abspath(file_path)
        cid = card_id or compute_card_id(file_path)
        card_title = (title or os.path.splitext(os.path.basename(raw_abs))[0]).strip()
        now_iso = datetime.datetime.now().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO pushed_cards (file_path, content_hash, pushed_at, card_id, title, raw_path)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (norm, content_hash, now_iso, cid, card_title, raw_abs),
            )
        return cur.rowcount == 1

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


def build_card_push_message(file_path: str, card_data: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """Format the mobile summary message + inline keyboard markup."""
    info = _extract_card_summary_from_file(file_path) if not card_data else {
        "title": str(card_data.get("title") or os.path.splitext(os.path.basename(file_path))[0]).strip(),
        "category": str(card_data.get("category") or "知识卡片").strip(),
        "core_concepts": str(card_data.get("core_concepts") or card_data.get("summary") or "").strip(),
        "action_sop": str(card_data.get("action_sop") or card_data.get("if_then") or "").strip(),
    }

    title = info["title"]
    category = info["category"] or "知识卡片"
    concept_line = _one_sentence(info["core_concepts"]) or "已入库，点击下方查看全文。"
    sop_lines = _truncate_lines(info["action_sop"], max_lines=3)

    lines = [
        f"🆕 新卡片 · {category}",
        f"《{title}》",
        f"💡 {concept_line}",
    ]
    if sop_lines:
        lines.append(f"🛠️ {sop_lines}")

    text = "\n".join(lines)
    if len(text) > TELEGRAM_MAX_LEN - 100:
        text = text[: TELEGRAM_MAX_LEN - 101] + "…"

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


def notify_new_card(
    file_path: str,
    card_data: dict[str, Any] | None = None,
    source: str = "inbox",
    store: PushedCardStore | None = None,
    send_attachment: bool = False,
) -> bool:
    """Push a newly created card directly to Telegram (1 summary message; .md sent on '看全文' click).

    Only pushes AFTER verifying the card file exists on disk (and synced when configured).
    Guaranteed never to raise exceptions into caller.
    Returns True if pushed, False if skipped/deduped/disabled/missing/failed.
    """
    try:
        if not verify_card_persisted(file_path):
            return False

        effective_source = source
        if source in ("watcher", "poll") and _is_auto_generated_card(file_path):
            effective_source = "auto"

        card_store = store or PushedCardStore()
        title = (card_data or {}).get("title") or os.path.splitext(os.path.basename(file_path))[0]
        cid = compute_card_id(file_path)

        if not _should_push_for_source(effective_source):
            # Still mark auto cards in pushed_cards so polling never re-scans them
            if effective_source == "auto" and not card_store.is_pushed(file_path):
                card_store.mark_pushed(file_path, "auto-skipped", card_id=cid, title=title)
            logger.debug(f"Card push disabled for source={effective_source}: {file_path}")
            return False

        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if not token or not chat_id:
            logger.info("Skipping card push: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured.")
            return False

        if card_store.is_pushed(file_path):
            return False

        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            chash = compute_content_hash(f.read())

        if not _can_send_single_now():
            ok = _send_telegram_message(
                token,
                chat_id,
                f"📚 10 分钟内新卡较多，已折叠通知：《{title}》已入库。",
            )
            if ok:
                card_store.mark_pushed(file_path, chash, card_id=cid, title=title)
            return ok

        text, markup = build_card_push_message(file_path, card_data=card_data)
        ok = _send_telegram_message(token, chat_id, text, reply_markup=markup)
        if ok:
            card_store.mark_pushed(file_path, chash, card_id=cid, title=title)
            if send_attachment and os.path.exists(file_path):
                _send_telegram_document(token, chat_id, file_path)
        return ok
    except Exception as e:
        logger.error(f"Failed to push new card notification for {file_path}: {e}")
        return False


def notify_new_card_async(
    file_path: str,
    card_data: dict[str, Any] | None = None,
    source: str = "inbox",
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
        kwargs={"file_path": file_path, "card_data": card_data, "source": source},
        daemon=True,
    ).start()


def notify_cards_batch(
    cards: list[tuple[str, dict[str, Any] | None]],
    source: str = "inbox",
    store: PushedCardStore | None = None,
    send_attachment: bool = False,
) -> dict[str, int]:
    """Push a batch of new cards with anti-flood capping: at most 3 single pushes + 1 merged list message."""
    result = {"single": 0, "merged": 0, "skipped": 0}
    try:
        if not _should_push_for_source(source):
            result["skipped"] = len(cards)
            return result

        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if not token or not chat_id:
            result["skipped"] = len(cards)
            return result

        card_store = store or PushedCardStore()
        fresh: list[tuple[str, dict[str, Any] | None, str, str, str]] = []
        for fpath, cdata in cards:
            if not verify_card_persisted(fpath):
                result["skipped"] += 1
                continue
            title = (cdata or {}).get("title") or os.path.splitext(os.path.basename(fpath))[0]
            cid = compute_card_id(fpath)
            if source in ("watcher", "poll") and _is_auto_generated_card(fpath) and not env_bool("PUSH_NEW_CARD_AUTO", False):
                if not card_store.is_pushed(fpath):
                    card_store.mark_pushed(fpath, "auto-skipped", card_id=cid, title=title)
                result["skipped"] += 1
                continue
            if card_store.is_pushed(fpath):
                result["skipped"] += 1
                continue
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                chash = compute_content_hash(f.read())
            fresh.append((fpath, cdata, chash, cid, title))

        overflow_items: list[tuple[str, str, str, str]] = []
        for fpath, cdata, chash, cid, title in fresh:
            if _can_send_single_now():
                text, markup = build_card_push_message(fpath, card_data=cdata)
                if _send_telegram_message(token, chat_id, text, reply_markup=markup):
                    card_store.mark_pushed(fpath, chash, card_id=cid, title=title)
                    result["single"] += 1
                    if send_attachment and os.path.exists(fpath):
                        _send_telegram_document(token, chat_id, fpath)
            else:
                overflow_items.append((fpath, chash, cid, title))

        if overflow_items:
            lines = [f"📚 还有 {len(overflow_items)} 张新卡片已入库（已合并防刷屏）："]
            for _, _, _, t in overflow_items:
                lines.append(f"• 《{t}》")
            if _send_telegram_message(token, chat_id, "\n".join(lines)):
                for fpath, chash, cid, title in overflow_items:
                    card_store.mark_pushed(fpath, chash, card_id=cid, title=title)
                result["merged"] = len(overflow_items)
    except Exception as e:
        logger.error(f"Batch card notification failed: {e}")
    return result


def poll_new_cards(
    skills_dir: str | None = None,
    store: PushedCardStore | None = None,
) -> dict[str, int]:
    """Polling fallback: seeds existing cards on first deploy, then pushes any unpushed new cards."""
    target_dir = skills_dir or SKILLS_DIR
    card_store = store or PushedCardStore()

    if not target_dir or not os.path.isdir(target_dir):
        return {"single": 0, "merged": 0, "skipped": 0, "seeded": 0}

    if card_store.count() == 0:
        seeded = card_store.seed_existing_cards(target_dir)
        return {"single": 0, "merged": 0, "skipped": 0, "seeded": seeded}

    unpushed: list[tuple[str, dict[str, Any] | None]] = []
    for root, _, files in os.walk(target_dir):
        for fname in files:
            if not fname.endswith(".md"):
                continue
            fpath = os.path.join(root, fname)
            if not card_store.is_pushed(fpath):
                unpushed.append((fpath, None))

    if not unpushed:
        return {"single": 0, "merged": 0, "skipped": 0, "seeded": 0}

    stats = notify_cards_batch(unpushed, source="poll", store=card_store)
    stats["seeded"] = 0
    return stats
