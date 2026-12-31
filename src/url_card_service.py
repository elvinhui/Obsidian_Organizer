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
import sys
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


def _safe_card_filename(title: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "-", (title or "").strip())
    cleaned = "".join(c for c in cleaned if c.isprintable()).strip().strip(".")
    return cleaned or "Untitled"


def generate_card_for_url(
    url: str,
    *,
    skills_dir: str | None = None,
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
            audio_path = extractor.download_audio(url)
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


def generate_and_push_card_for_url(
    url: str,
    *,
    store: PushedCardStore | None = None,
    chat_id: str | int | None = None,
    now: datetime.datetime | None = None,
    skills_dir: str | None = None,
) -> dict[str, Any]:
    """Check URL dedup, generate card via existing pipeline, and push immediately via telegram_notify.

    Returns one of:
      - {"status": "duplicate", "title": str, "file_path": str}
      - {"status": "pushed", "title": str, "file_path": str}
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

    generated = generate_card_for_url(url, skills_dir=skills_dir)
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

    return {
        "status": "pushed",
        "title": title,
        "file_path": file_path,
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="Generate and push a knowledge card from a URL.")
    parser.add_argument("--url", required=True, help="Source URL to process")
    parser.add_argument("--chat-id", default="", help="Optional target Telegram chat_id")
    parser.add_argument("--db-path", default="", help="Optional pushed_cards SQLite DB path")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    store = PushedCardStore(args.db_path) if args.db_path else PushedCardStore()
    try:
        res = generate_and_push_card_for_url(
            args.url,
            store=store,
            chat_id=args.chat_id or None,
        )
        print(RESULT_MARKER + json.dumps(res, ensure_ascii=False), flush=True)
        return 0
    except Exception as e:
        err_payload = {"status": "error", "error": str(e)}
        print(RESULT_MARKER + json.dumps(err_payload, ensure_ascii=False), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
