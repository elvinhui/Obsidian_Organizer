"""Direct URL-to-card generation and immediate Telegram push service.

Reuses the existing Feynman-Juicer (video) and Extractor+AI+Template (webpage/article)
pipelines, deduplicates by normalized source URL via PushedCardStore, and pushes cards
immediately via telegram_notify (bypassing quiet hours for user-initiated requests).
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import urllib.parse
from typing import Any

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SRC_DIR, ".."))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    from src.telegram_notify import PushedCardStore, normalize_source_url, notify_new_card
except ImportError:
    from telegram_notify import PushedCardStore, normalize_source_url, notify_new_card

logger = logging.getLogger(__name__)

VIDEO_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "douyin.com",
    "v.douyin.com",
    "bilibili.com",
    "b23.tv",
)

RESULT_MARKER = "__URL_CARD_RESULT__:"

_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]（）【】「」『』，。！？、；：]+", re.IGNORECASE)
_TRAILING_PUNCT = ".,!?;:)>]}'\"`~，。！？；：）】」』"


def extract_url_from_message(text: str | None) -> str | None:
    """Extract the first http(s) URL from a user message (including Douyin share copy)."""
    if not text:
        return None
    m = _URL_RE.search(text)
    if not m:
        return None
    url = m.group(0).rstrip(_TRAILING_PUNCT).strip()
    if not url.startswith(("http://", "https://")):
        return None
    return url


def is_video_url(url: str) -> bool:
    lower = (url or "").lower()
    return any(domain in lower for domain in VIDEO_DOMAINS)


def is_douyin_url(url: str) -> bool:
    lower = (url or "").lower()
    return "douyin.com" in lower or "v.douyin.com" in lower


def get_douyin_proxy() -> str:
    """Read DOUYIN_PROXY from environment (never hardcoded)."""
    return (os.getenv("DOUYIN_PROXY") or "").strip()


def check_proxy_reachable(proxy_url: str, timeout: float = 3.0) -> bool:
    """Check whether a configured proxy (socks5/http) is reachable via TCP (+ SOCKS5 greeting)."""
    raw = (proxy_url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = parsed.hostname
        port = parsed.port or (1080 if parsed.scheme.startswith("socks") else 8080)
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            if parsed.scheme.startswith("socks5"):
                # SOCKS5 greeting: version=5, 2 methods (no-auth=0x00, user/pass=0x02)
                sock.sendall(b"\x05\x02\x00\x02")
                resp = sock.recv(2)
                return len(resp) == 2 and resp[0] == 5
            return True
    except Exception as e:
        logger.warning(f"Proxy reachability check failed: {e}")
        return False


class DouyinRetryQueue:
    """Lightweight SQLite retry queue for Douyin links received while X7d proxy is offline."""

    def __init__(self, db_path: str):
        self.db_path = db_path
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
                CREATE TABLE IF NOT EXISTS douyin_retry_queue (
                    norm_url  TEXT PRIMARY KEY,
                    url       TEXT NOT NULL,
                    raw_text  TEXT NOT NULL DEFAULT '',
                    chat_id   TEXT NOT NULL DEFAULT '',
                    queued_at TEXT NOT NULL,
                    attempts  INTEGER NOT NULL DEFAULT 0
                )
                """
            )

    def enqueue(self, url: str, raw_text: str = "", chat_id: str | int | None = None) -> bool:
        norm_url = normalize_source_url(url) or (url or "").strip()
        if not norm_url:
            return False
        now_iso = datetime.datetime.now().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO douyin_retry_queue (norm_url, url, raw_text, chat_id, queued_at, attempts)
                VALUES (?, ?, ?, ?, ?, 0)
                ON CONFLICT(norm_url) DO UPDATE SET
                    url = excluded.url,
                    raw_text = CASE WHEN excluded.raw_text != '' THEN excluded.raw_text ELSE douyin_retry_queue.raw_text END,
                    chat_id = CASE WHEN excluded.chat_id != '' THEN excluded.chat_id ELSE douyin_retry_queue.chat_id END
                """,
                (norm_url, url, raw_text or "", str(chat_id or ""), now_iso),
            )
        return True

    def list_pending(self, exclude_url: str | None = None) -> list[dict[str, Any]]:
        ex_norm = normalize_source_url(exclude_url) if exclude_url else ""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT norm_url, url, raw_text, chat_id, queued_at, attempts FROM douyin_retry_queue ORDER BY queued_at ASC"
            ).fetchall()
        return [dict(r) for r in rows if not ex_norm or r["norm_url"] != ex_norm]

    def remove(self, url: str) -> None:
        norm_url = normalize_source_url(url) or (url or "").strip()
        if not norm_url:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM douyin_retry_queue WHERE norm_url = ?", (norm_url,))

    def increment_attempt(self, url: str) -> None:
        norm_url = normalize_source_url(url) or (url or "").strip()
        if not norm_url:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE douyin_retry_queue SET attempts = attempts + 1 WHERE norm_url = ?",
                (norm_url,),
            )


def parse_douyin_share_text(raw_text: str | None, url: str) -> dict[str, Any]:
    """Extract clean title and hashtags from a Douyin share copy string.

    Handles both '#标签' and Douyin's space-separated '# 标签' / full-width '＃标签' formats.
    """
    text = (raw_text or "").strip()

    # Extract hashtags (#标签, # 标签, ＃标签) preserving order and deduplicating
    raw_tags = re.findall(r"[#＃]\s*([\w\u4e00-\u9fff\-]+)", text)
    seen_tags: set[str] = set()
    tags: list[str] = []
    for t in raw_tags:
        tag = f"#{t.strip()}"
        if tag not in seen_tags:
            seen_tags.add(tag)
            tags.append(tag)

    # Strip URL, hashtags, and Douyin share boilerplate to recover the title
    cleaned = _URL_RE.sub(" ", text)
    cleaned = re.sub(r"[#＃]\s*[\w\u4e00-\u9fff\-]+", " ", cleaned)
    author_bracket = re.search(r"【([^】]+)】", cleaned)
    cleaned = re.sub(r"^\s*\d+(?:\.\d+)?\s*", "", cleaned)
    cleaned = re.sub(r"复制打开抖音[，,\s]*看看", " ", cleaned)
    cleaned = re.sub(r"【[^】]*的作品】", " ", cleaned)
    cleaned = re.sub(r"复制此链接[，,\s]*打开(?:Dou音|抖音)搜索[，,\s]*直接观看视频[！!]?", " ", cleaned)
    cleaned = re.sub(r"长按复制此条消息[，,\s]*打开抖音搜索[，,\s]*查看TA的更多作品[！!]?", " ", cleaned)
    # Remove short Douyin share tokens like "yGi:/", "FHv:/", "07/14", "I@I.IV", ":4pm", "r@E.oD"
    cleaned = re.sub(r"(?:^|\s)[A-Za-z0-9]{0,4}[:/@][A-Za-z0-9./:_-]{1,8}(?=\s|$)", " ", cleaned)
    cleaned = re.sub(r"(?:^|\s)\d{1,2}/\d{1,2}(?=\s|$)", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ，。、：:！!？?-|")

    if not cleaned and author_bracket:
        cleaned = author_bracket.group(1).strip()

    if not cleaned:
        m_id = re.search(r"(?:v\.douyin\.com/|video/)([A-Za-z0-9_-]+)", url or "")
        cleaned = f"抖音视频_{m_id.group(1)}" if m_id else "抖音视频"

    if len(cleaned) > 60:
        cleaned = cleaned[:59] + "…"

    return {
        "title": cleaned,
        "tags": tags,
        "raw_text": text,
        "source_url": url,
    }


def generate_douyin_fallback_card(
    url: str,
    raw_text: str | None = None,
    *,
    skills_dir: str | None = None,
    error_reason: str = "",
) -> dict[str, Any]:
    """Generate a title-only fallback card from Douyin share copy when video extraction fails.

    Never writes raw error text onto the card surface.
    """
    try:
        from src.config import SKILLS_DIR
    except ImportError:
        from config import SKILLS_DIR

    parsed = parse_douyin_share_text(raw_text, url)
    title = parsed["title"]
    tags = list(parsed["tags"])
    md_tags = list(tags)
    if "#抖音" not in md_tags:
        md_tags.append("#抖音")
    if "#仅标题" not in md_tags:
        md_tags.append("#仅标题")

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    tags_yaml = "\n  - ".join(md_tags)
    tags_display = " ".join(tags) if tags else "无"

    md_lines = [
        "---",
        f"创建时间: {now_str}",
        "tags:",
        f"  - {tags_yaml}",
        f"source: {url}",
        "状态: 仅标题，未抓取视频内容",
        "---",
        "",
        f"# {title}",
        "",
        "> ⚠️ **仅标题，未抓取视频内容**",
        "",
        "## 📌 分享文案信息",
        f"- **标题**：{title}",
        f"- **标签**：{tags_display}",
        f"- **原链接**：{url}",
    ]
    if parsed["raw_text"]:
        md_lines.extend(["", "## 📝 原始分享文案", parsed["raw_text"]])
    md_content = "\n".join(md_lines) + "\n"

    target_skills_dir = skills_dir or SKILLS_DIR
    os.makedirs(target_skills_dir, exist_ok=True)
    safe_title = _safe_card_filename(title)
    out_file = os.path.join(target_skills_dir, f"{safe_title}.md")
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(md_content)
        f.flush()
        os.fsync(f.fileno())

    summary_parts = ["仅标题，未抓取视频内容"]
    if tags:
        summary_parts.append(f"标签：{' '.join(tags)}")
    summary_parts.append(f"原链接：{url}")

    card_data = {
        "title": title,
        "category": "抖音（仅标题）",
        "tags": md_tags,
        "core_concepts": "\n".join(summary_parts),
        "action_sop": "",
        "source_url": url,
    }
    return {
        "file_path": out_file,
        "title": title,
        "card_data": card_data,
        "source_url": url,
    }


def _safe_card_filename(title: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "-", (title or "").strip())
    cleaned = "".join(c for c in cleaned if c.isprintable()).strip().strip(".")
    return cleaned or "Untitled"


def generate_card_for_url(
    url: str,
    *,
    skills_dir: str | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    """Generate and persist a markdown knowledge card for a URL using existing pipelines.

    Returns {"file_path": str, "title": str, "card_data": dict, "source_url": str}.
    Raises on extraction/generation/write failure.
    """
    if is_video_url(url):
        from feynman_juicer.juicer_engine import JuicerEngine
        from feynman_juicer.media_extractor import MediaExtractor
        from config import SKILLS_DIR

        target_skills_dir = skills_dir or SKILLS_DIR
        extractor = MediaExtractor()
        engine = JuicerEngine()
        audio_path: str | None = None
        try:
            douyin_proxy = proxy if is_douyin_url(url) else None
            audio_path = extractor.download_audio(url, proxy=douyin_proxy)
            data = engine.juice_audio(audio_path)
            md_content = engine.render_obsidian_card(data, url)
            title = str(data.get("title") or "Untitled").strip() or "Untitled"
            safe_title = _safe_card_filename(title)
            os.makedirs(target_skills_dir, exist_ok=True)
            out_file = os.path.join(target_skills_dir, f"{safe_title}.md")
            with open(out_file, "w", encoding="utf-8") as f:
                f.write(md_content)
                f.flush()
                os.fsync(f.fileno())
            return {
                "file_path": out_file,
                "title": title,
                "card_data": data,
                "source_url": url,
            }
        finally:
            if audio_path and os.path.exists(audio_path):
                try:
                    os.remove(audio_path)
                except OSError:
                    pass

    # Non-video URL: reuse extractor + ai_engine + template_engine
    from ai_engine import generate_deep_structured_json, generate_structured_json
    from extractor import process_url_or_path
    from template_engine import render_and_save

    raw_text = process_url_or_path(url)
    if not raw_text or not str(raw_text).strip():
        raise ValueError("未能从链接提取到正文内容")

    if len(raw_text) >= 8000:
        structured_data = generate_deep_structured_json(raw_text, context_tag="Telegram直发")
    else:
        structured_data = generate_structured_json(raw_text, context_tag="Telegram直发")

    if not isinstance(structured_data, dict):
        raise ValueError("AI 结构化卡片返回格式无效")

    structured_data = {**structured_data, "source_url": url}
    saved_path = render_and_save(structured_data)
    if not saved_path or not os.path.isfile(saved_path):
        raise RuntimeError("卡片文件写入失败")

    title = str(structured_data.get("title") or os.path.splitext(os.path.basename(saved_path))[0]).strip()
    return {
        "file_path": saved_path,
        "title": title,
        "card_data": structured_data,
        "source_url": url,
    }


def _retry_queued_douyin_items(
    *,
    card_store: PushedCardStore,
    retry_queue: DouyinRetryQueue,
    proxy: str,
    exclude_url: str,
    now: datetime.datetime | None = None,
    skills_dir: str | None = None,
) -> dict[str, int]:
    """Best-effort retry of previously queued Douyin URLs once X7d proxy is online."""
    stats = {"retried": 0, "succeeded": 0, "skipped_dup": 0, "failed": 0}
    pending = retry_queue.list_pending(exclude_url=exclude_url)
    for item in pending:
        if proxy and not check_proxy_reachable(proxy):
            break
        q_url = item["url"]
        q_chat = item["chat_id"] or None
        stats["retried"] += 1
        if card_store.find_by_source_url(q_url):
            retry_queue.remove(q_url)
            stats["skipped_dup"] += 1
            continue
        try:
            generated = generate_card_for_url(q_url, skills_dir=skills_dir, proxy=proxy)
            pushed = notify_new_card(
                generated["file_path"],
                card_data=generated.get("card_data"),
                source="user_direct",
                store=card_store,
                source_url=q_url,
                now=now,
                ignore_quiet_hours=True,
                bypass_rate_limit=True,
                chat_id=q_chat,
            )
            if pushed:
                retry_queue.remove(q_url)
                stats["succeeded"] += 1
            else:
                retry_queue.increment_attempt(q_url)
                stats["failed"] += 1
        except Exception as e:
            logger.warning(f"Queued Douyin retry failed for {q_url}: {e}")
            retry_queue.increment_attempt(q_url)
            stats["failed"] += 1
    return stats


def generate_and_push_card_for_url(
    url: str,
    *,
    store: PushedCardStore | None = None,
    chat_id: str | int | None = None,
    now: datetime.datetime | None = None,
    skills_dir: str | None = None,
    raw_text: str | None = None,
    retry_queued: bool = True,
) -> dict[str, Any]:
    """Check URL dedup, generate card via existing pipeline, and push immediately via telegram_notify.

    For Douyin URLs:
    - If DOUYIN_PROXY is configured and unreachable, enqueues the URL and returns
      {"status": "queued_offline"} WITHOUT generating a title-only card.
    - If DOUYIN_PROXY is reachable, processes the URL via proxy and also retries any
      previously queued Douyin items.
    - If extraction fails for non-proxy reasons, falls back to a title-only card marked
      '仅标题，未抓取视频内容' with the normal interactive buttons.

    Returns one of:
      - {"status": "duplicate", "title": str, "file_path": str}
      - {"status": "queued_offline", "url": str}
      - {"status": "pushed", "title": str, "file_path": str}
      - {"status": "pushed_fallback", "title": str, "file_path": str, "reason": str}
    Raises RuntimeError/Exception on generation or push failure.
    """
    card_store = store or PushedCardStore()
    existing = card_store.find_by_source_url(url)
    if existing:
        existing_title = (
            (existing.get("title") or "").strip()
            or os.path.splitext(os.path.basename(existing.get("raw_path") or existing.get("file_path") or ""))[0]
            or "已有卡片"
        )
        return {
            "status": "duplicate",
            "title": existing_title,
            "file_path": existing.get("raw_path") or existing.get("file_path") or "",
        }

    retry_queue = DouyinRetryQueue(card_store.db_path)
    douyin_proxy = get_douyin_proxy() if is_douyin_url(url) else ""

    if is_douyin_url(url) and douyin_proxy:
        if not check_proxy_reachable(douyin_proxy):
            retry_queue.enqueue(url, raw_text=raw_text or "", chat_id=chat_id)
            logger.info(f"Douyin proxy unreachable; queued {url} for later retry.")
            return {"status": "queued_offline", "url": url}

    fallback_reason = ""
    try:
        generated = generate_card_for_url(url, skills_dir=skills_dir, proxy=douyin_proxy or None)
        result_status = "pushed"
    except Exception as orig_err:
        if not is_douyin_url(url):
            raise
        if douyin_proxy and not check_proxy_reachable(douyin_proxy):
            retry_queue.enqueue(url, raw_text=raw_text or "", chat_id=chat_id)
            logger.warning(f"Douyin proxy went offline during extraction; queued {url}.")
            return {"status": "queued_offline", "url": url}
        logger.warning(f"Douyin media extraction failed ({orig_err}); generating title-only fallback card.")
        fallback_reason = str(orig_err).strip() or orig_err.__class__.__name__
        generated = generate_douyin_fallback_card(
            url,
            raw_text=raw_text,
            skills_dir=skills_dir,
            error_reason=fallback_reason,
        )
        result_status = "pushed_fallback"

    file_path = generated["file_path"]
    title = generated["title"]
    card_data = generated.get("card_data")

    pushed = notify_new_card(
        file_path,
        card_data=card_data,
        source="user_direct",
        store=card_store,
        source_url=url,
        now=now,
        ignore_quiet_hours=True,
        bypass_rate_limit=True,
        chat_id=chat_id,
    )
    if not pushed:
        raise RuntimeError("卡片已生成但 Telegram 推送失败")

    if is_douyin_url(url):
        retry_queue.remove(url)
        if retry_queued and douyin_proxy:
            _retry_queued_douyin_items(
                card_store=card_store,
                retry_queue=retry_queue,
                proxy=douyin_proxy,
                exclude_url=url,
                now=now,
                skills_dir=skills_dir,
            )

    res: dict[str, Any] = {
        "status": result_status,
        "title": title,
        "file_path": file_path,
    }
    if fallback_reason:
        res["reason"] = fallback_reason
    return res


def _main() -> int:
    parser = argparse.ArgumentParser(description="Generate and push a knowledge card from a URL.")
    parser.add_argument("--url", required=True, help="Source URL to process")
    parser.add_argument("--chat-id", default="", help="Optional target Telegram chat_id")
    parser.add_argument("--db-path", default="", help="Optional pushed_cards SQLite DB path")
    parser.add_argument("--raw-text", default="", help="Optional original user message / share copy")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    store = PushedCardStore(args.db_path) if args.db_path else PushedCardStore()
    try:
        res = generate_and_push_card_for_url(
            args.url,
            store=store,
            chat_id=args.chat_id or None,
            raw_text=args.raw_text or None,
        )
        print(RESULT_MARKER + json.dumps(res, ensure_ascii=False), flush=True)
        return 0
    except Exception as e:
        err_payload = {"status": "error", "error": str(e)}
        print(RESULT_MARKER + json.dumps(err_payload, ensure_ascii=False), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
