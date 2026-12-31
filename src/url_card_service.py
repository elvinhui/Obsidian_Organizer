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


def is_douyin_url(url: str) -> bool:
    lower = (url or "").lower()
    return "douyin.com" in lower or "v.douyin.com" in lower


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
    raw_text: str | None = None,
) -> dict[str, Any]:
    """Check URL dedup, generate card via existing pipeline, and push immediately via telegram_notify.

    For Douyin URLs, if video/audio extraction fails (e.g. expired cookies), falls back to
    generating and pushing a title-only card from the user's share copy (marked
    '仅标题，未抓取视频内容') with the normal interactive buttons.

    Returns one of:
      - {"status": "duplicate", "title": str, "file_path": str}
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

    fallback_reason = ""
    try:
        generated = generate_card_for_url(url, skills_dir=skills_dir)
        result_status = "pushed"
    except Exception as orig_err:
        if not is_douyin_url(url):
            raise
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
