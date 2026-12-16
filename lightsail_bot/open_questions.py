import html
import logging
import os
import random
import re
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


def get_open_questions_dir(base_path: str) -> str:
    """Gets the path to the open questions directory on FUSE."""
    return f"{base_path}/03 资产库_Areas/开放性思考"


def _extract_source_cards_from_content(content: str) -> list[str]:
    """Parse `关联卡片: [[Card1]]、[[Card2]]` from frontmatter or body."""
    match = re.search(r"关联卡片\s*[:：]\s*(.+)", content)
    if not match:
        return []
    return [m.strip() for m in re.findall(r"\[\[([^\]]+)\]\]", match.group(1)) if m.strip()]


def _extract_hint_from_content(content: str) -> str:
    """Parse `## 📎 来源卡片摘录` section into a concise spoiler hint."""
    match = re.search(r"##\s*📎\s*来源卡片摘录\s*\n(.*?)(?:\n##|\Z)", content, re.DOTALL)
    if not match:
        return ""
    lines = [ln.strip().lstrip("-* ") for ln in match.group(1).splitlines() if ln.strip()]
    return "；".join(lines[:2])[:260]


def _fallback_match_related_cards(base_path: str, text: str, limit: int = 2) -> list[str]:
    """Lightweight keyword fallback for legacy open-question files without `关联卡片`."""
    skills_dir = os.path.join(base_path, "05 技能库")
    if not os.path.isdir(skills_dir):
        return []
    tokens = set(re.findall(r"[\u4e00-\u9fa5]{2,}|[A-Za-z0-9]{3,}", text or ""))
    if not tokens:
        return []

    scored: list[tuple[int, str]] = []
    try:
        for fname in os.listdir(skills_dir):
            if not fname.endswith(".md"):
                continue
            title = fname[:-3]
            score = sum(1 for tok in tokens if tok in title)
            if score > 0:
                scored.append((score, title))
    except Exception as e:
        logger.debug(f"Legacy card fallback scan failed: {e}")
        return []

    scored.sort(key=lambda x: -x[0])
    return [title for _, title in scored[:limit]]


def pick_random_unanswered_question(
    base_path: str,
    read_card_titles: Optional[set[str]] = None,
    exclude_filename: Optional[str] = None,
) -> Optional[dict]:
    """Picks a random question still marked as '状态: 持续迭代'.

    Phase 2.5 rules:
    - Skips answered ('状态: 已回答') and skipped ('状态: 已跳过') questions.
    - When `read_card_titles` is provided and a question declares `关联卡片`,
      at least one linked card must be in `read_card_titles` (unread cards are not quizzed).
    - Legacy questions without `关联卡片` try lightweight title matching against `05 技能库`
      and never raise if nothing matches.
    """
    local_dir = get_open_questions_dir(base_path)

    try:
        if not os.path.exists(local_dir):
            logger.warning(f"Open questions dir does not exist: {local_dir}")
            return None

        files = [f for f in os.listdir(local_dir) if f.endswith(".md")]
        candidates = []

        for filename in files:
            if exclude_filename and filename == exclude_filename:
                continue
            filepath = os.path.join(local_dir, filename)
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    content = f.read()
                if "状态: 持续迭代" not in content:
                    continue

                source_cards = _extract_source_cards_from_content(content)
                if read_card_titles is not None and source_cards:
                    # Only quiz cards that the user has marked as read ("读过了")
                    if not any(card in read_card_titles for card in source_cards):
                        continue

                candidates.append(
                    {
                        "filename": filename,
                        "content": content,
                        "filepath": filepath,
                        "source_cards": source_cards,
                    }
                )
            except Exception as e:
                logger.error(f"Failed to read {filepath}: {e}")

        if not candidates:
            return None

        pick = random.choice(candidates)
        content = pick["content"]
        prompt_match = re.search(r"## ❓ 命题重述.*?>(.*?)(?:\n##|\Z)", content, re.DOTALL)
        if prompt_match:
            prompt_text = prompt_match.group(1).strip()
            prompt_text = re.sub(r"^\*\*当前思考的问题是：\*\*\s*\n?>?\s*", "", prompt_text).strip()
        else:
            prompt_text = content[:300] + "..."

        source_cards = pick["source_cards"]
        if not source_cards:
            source_cards = _fallback_match_related_cards(
                base_path, f"{pick['filename']} {prompt_text}", limit=2
            )

        hint_excerpt = _extract_hint_from_content(content)

        return {
            "filename": pick["filename"],
            "prompt": prompt_text,
            "full_content": content,
            "filepath": pick["filepath"],
            "source_cards": source_cards,
            "hint_excerpt": hint_excerpt,
        }
    except Exception as e:
        logger.error(f"Error picking random question: {e}")
        return None


def format_open_question_html(pick_data: dict) -> str:
    """Format an open question with source card title and <tg-spoiler> hint (HTML parse_mode)."""
    prompt = html.escape(str(pick_data.get("prompt") or "").strip())
    source_cards = pick_data.get("source_cards") or []
    hint = str(pick_data.get("hint_excerpt") or "").strip()

    lines = [f"💭 {prompt}"]
    if source_cards:
        joined_titles = "》、《".join(html.escape(c) for c in source_cards[:2])
        lines.append(f"📎 来自：《{joined_titles}》")
    if hint:
        lines.append(f"<tg-spoiler>提示：{html.escape(hint)}</tg-spoiler>")
    return "\n".join(lines)


def skip_question(pick_data: dict) -> bool:
    """Marks the open question file as '状态: 已跳过' so it won't be picked again."""
    try:
        filepath = pick_data["filepath"]
        content = pick_data["full_content"]
        if "状态: 持续迭代" in content:
            content = content.replace("状态: 持续迭代", "状态: 已跳过", 1)
        else:
            content = "状态: 已跳过\n" + content
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        logger.info(f"Marked open question as skipped: {filepath}")
        return True
    except Exception as e:
        logger.error(f"Error skipping open question: {e}")
        return False


def save_answer(pick_data: dict, answer: str) -> bool:
    """Saves the user's answer to the file and updates its state to '已回答'."""
    try:
        content = pick_data["full_content"]
        filepath = pick_data["filepath"]

        content = content.replace("状态: 持续迭代", "状态: 已回答")

        target_section = "> **一句话回答：**"
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        answer_block = f"\n\n**[{timestamp}] 我的3句话破局**\n{answer}\n"

        if target_section in content:
            content = content.replace(target_section, target_section + answer_block)
        else:
            content += f"\n\n{target_section}{answer_block}"

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())

        logger.info(f"Successfully saved answer to {filepath}")
        return True
    except Exception as e:
        logger.error(f"Error saving answer: {e}")
        return False
