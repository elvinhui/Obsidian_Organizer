import html
import logging
import os
import random
import re
from datetime import datetime
from typing import Any, Callable, Optional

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


def _extract_status_from_content(content: str) -> str:
    """Parse `状态: ...` from frontmatter/body."""
    match = re.search(r"状态\s*[:：]\s*([^\n\r]+)", content)
    return match.group(1).strip() if match else ""


def _extract_hint_from_content(content: str) -> str:
    """Parse `## 📎 来源卡片摘录` section into a concise spoiler hint."""
    match = re.search(r"##\s*📎\s*来源卡片摘录\s*\n(.*?)(?:\n##|\Z)", content, re.DOTALL)
    if not match:
        return ""
    lines = [ln.strip().lstrip("-* ") for ln in match.group(1).splitlines() if ln.strip()]
    return "；".join(lines[:2])[:260]


def _extract_prompt_from_content(content: str) -> str:
    prompt_match = re.search(r"## ❓ 命题重述.*?>(.*?)(?:\n##|\Z)", content, re.DOTALL)
    if prompt_match:
        prompt_text = prompt_match.group(1).strip()
        prompt_text = re.sub(r"^\*\*当前思考的问题是：\*\*\s*\n?>?\s*", "", prompt_text).strip()
        return prompt_text
    return content[:300] + "..."


def _extract_card_excerpt(content: str, max_chars: int = 140) -> str:
    """Extract a one-sentence core concept excerpt from a skill card body."""
    if not content:
        return ""
    match = re.search(
        r"(?:核心概念|核心原理|一句话|Core Concept)[^\n]*\n+([^\n#]+)",
        content,
        re.IGNORECASE,
    )
    if match:
        line = match.group(1).strip().lstrip("> -*")
    else:
        body = re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, count=1, flags=re.DOTALL)
        lines = [
            ln.strip().lstrip("#> -*")
            for ln in body.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        line = lines[0] if lines else ""
    line = " ".join(line.split())
    if len(line) > max_chars:
        line = line[: max_chars - 1] + "…"
    return line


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


def _build_pick_data(
    filename: str,
    filepath: str,
    content: str,
    base_path: str,
    source_cards: Optional[list[str]] = None,
    allow_legacy_fallback: bool = True,
) -> dict[str, Any]:
    prompt_text = _extract_prompt_from_content(content)
    cards = list(source_cards) if source_cards is not None else _extract_source_cards_from_content(content)
    if not cards and allow_legacy_fallback:
        cards = _fallback_match_related_cards(base_path, f"{filename} {prompt_text}", limit=2)
    hint_excerpt = _extract_hint_from_content(content)
    return {
        "filename": filename,
        "prompt": prompt_text,
        "full_content": content,
        "filepath": filepath,
        "source_cards": cards,
        "hint_excerpt": hint_excerpt,
    }


def sync_oq_index(base_path: str, store: Any) -> dict[str, int]:
    """Incrementally sync open-question directory into habit.db's `oq_index` by mtime.

    Unchanged files (same mtime) are NEVER opened or read, avoiding slow FUSE full scans.
    """
    local_dir = get_open_questions_dir(base_path)
    stats = {"total": 0, "updated": 0, "skipped": 0, "deleted": 0}
    if not os.path.exists(local_dir):
        return stats

    existing_map = store.get_oq_index_map()
    files = [f for f in os.listdir(local_dir) if f.endswith(".md")]
    stats["total"] = len(files)
    file_set = set(files)
    stats["deleted"] = store.delete_oq_index_missing(file_set)

    for filename in files:
        filepath = os.path.join(local_dir, filename)
        try:
            mtime = os.path.getmtime(filepath)
        except OSError:
            continue
        prev = existing_map.get(filename)
        if prev is not None and abs(prev["mtime"] - mtime) < 1e-3 and prev["filepath"] == filepath:
            stats["skipped"] += 1
            continue

        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
            source_cards = _extract_source_cards_from_content(content)
            status = _extract_status_from_content(content)
            store.upsert_oq_index(filename, filepath, source_cards, status, mtime)
            stats["updated"] += 1
        except Exception as e:
            logger.error(f"Failed indexing open question {filepath}: {e}")

    return stats


def pick_question_for_card(
    base_path: str,
    card_title: str,
    store: Any,
    exclude_filename: Optional[str] = None,
) -> Optional[dict]:
    """Fast indexed lookup for an unanswered open question explicitly linked to `card_title`.

    - Syncs `oq_index` incrementally by mtime (0 full-directory reads when up to date).
    - Excludes legacy questions that have no `关联卡片`.
    - Reads ONLY the single matched question file.
    """
    clean_title = (card_title or "").strip()
    if not clean_title:
        return None

    sync_oq_index(base_path, store)
    candidates = store.query_oq_candidates(
        card_titles={clean_title},
        exclude_filename=exclude_filename,
        require_linked=True,
    )
    if not candidates:
        return None

    chosen = random.choice(candidates)
    filepath = chosen["filepath"]
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        logger.error(f"Failed reading matched open question {filepath}: {e}")
        return None

    return _build_pick_data(
        filename=chosen["filename"],
        filepath=filepath,
        content=content,
        base_path=base_path,
        source_cards=chosen["source_cards"],
        allow_legacy_fallback=False,
    )


def create_question_for_card(
    base_path: str,
    card_title: str,
    card_content: str,
    store: Any = None,
    generator_fn: Optional[Callable[[str, str], str]] = None,
    cancel_event: Any = None,
) -> Optional[dict[str, Any]]:
    """Generate a new contextual open question for `card_title`, save to vault, and update oq_index.

    If `cancel_event` is set before disk write (e.g. caller timed out), aborts cleanly without
    writing an orphan markdown file or updating oq_index.
    """
    if cancel_event is not None and cancel_event.is_set():
        return None

    clean_title = (card_title or "未命名卡片").strip()
    excerpt = _extract_card_excerpt(card_content) or f"围绕《{clean_title}》的核心概念与行动准则。"

    question_text = ""
    if generator_fn is not None:
        try:
            question_text = (generator_fn(clean_title, card_content[:2500]) or "").strip()
        except Exception as e:
            logger.warning(f"Custom question generator failed for {clean_title}: {e}")

    # Re-check cancellation right before touching disk so timed-out threads never leave orphan files
    if cancel_event is not None and cancel_event.is_set():
        logger.info(f"Aborted writing orphan question for {clean_title!r} (task cancelled/timed out).")
        return None

    if not question_text:
        question_text = (
            f"结合《{clean_title}》（{excerpt}），在接下来 48 小时内，你准备在哪一个具体场景里用它替代旧习惯？"
        )

    safe_title = re.sub(r'[\\/*?:"<>|]', "", clean_title)[:36].strip() or "卡片思考"
    local_dir = get_open_questions_dir(base_path)
    os.makedirs(local_dir, exist_ok=True)

    filename = f"💭 开放性思考：{safe_title}.md"
    filepath = os.path.join(local_dir, filename)
    if os.path.exists(filepath):
        ts_suffix = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"💭 开放性思考：{safe_title}_{ts_suffix}.md"
        filepath = os.path.join(local_dir, filename)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    content = f"""---
创建时间: {now_str}
标签: #深度思考 #认知复盘
状态: 持续迭代
关联卡片: [[{clean_title}]]
---
# 💭 开放性思考：{safe_title}

## ❓ 命题重述 (The Prompt)
> **当前思考的问题是：**
> {question_text}

## 📎 来源卡片摘录
- **《{clean_title}》**：{excerpt}

## 🎯 核心破局点 (My Stance)
> **一句话回答：** 

## 🛠️ 现实映射与论证 (Reality Check)
- **破局逻辑 (为什么这么想)：**
- **现实映射 (结合我当前的实际场景)：**
  - 

## 👣 48小时落地动作 (Next Action)
- [ ] 
"""

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())

    if store is not None:
        try:
            store.upsert_oq_index(
                filename=filename,
                filepath=filepath,
                source_cards=[clean_title],
                status="持续迭代",
                mtime=os.path.getmtime(filepath),
            )
        except Exception as e:
            logger.warning(f"Failed to update oq_index for generated question {filename}: {e}")

    return _build_pick_data(
        filename=filename,
        filepath=filepath,
        content=content,
        base_path=base_path,
        source_cards=[clean_title],
        allow_legacy_fallback=False,
    )


def pick_random_unanswered_question(
    base_path: str,
    read_card_titles: Optional[set[str]] = None,
    exclude_filename: Optional[str] = None,
    store: Any = None,
) -> Optional[dict]:
    """Picks a random question still marked as '状态: 持续迭代'.

    When `store` is supplied, uses incremental `oq_index` so only the single chosen file is read.
    """
    local_dir = get_open_questions_dir(base_path)

    try:
        if not os.path.exists(local_dir):
            logger.warning(f"Open questions dir does not exist: {local_dir}")
            return None

        if store is not None:
            sync_oq_index(base_path, store)
            candidates = store.query_oq_candidates(
                card_titles=read_card_titles,
                exclude_filename=exclude_filename,
                require_linked=False,
            )
            if not candidates:
                return None
            chosen = random.choice(candidates)
            with open(chosen["filepath"], "r", encoding="utf-8") as f:
                content = f.read()
            return _build_pick_data(
                filename=chosen["filename"],
                filepath=chosen["filepath"],
                content=content,
                base_path=base_path,
                source_cards=chosen["source_cards"],
            )

        # Fallback non-indexed path (for callers without HabitStore)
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
        return _build_pick_data(
            filename=pick["filename"],
            filepath=pick["filepath"],
            content=pick["content"],
            base_path=base_path,
            source_cards=pick["source_cards"],
        )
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


def skip_question(pick_data: dict, store: Any = None) -> bool:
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
        if store is not None and pick_data.get("filename"):
            store.update_oq_index_status(pick_data["filename"], "已跳过")
        logger.info(f"Marked open question as skipped: {filepath}")
        return True
    except Exception as e:
        logger.error(f"Error skipping open question: {e}")
        return False


def save_answer(pick_data: dict, answer: str, store: Any = None) -> bool:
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

        if store is not None and pick_data.get("filename"):
            store.update_oq_index_status(pick_data["filename"], "已回答")

        logger.info(f"Successfully saved answer to {filepath}")
        return True
    except Exception as e:
        logger.error(f"Error saving answer: {e}")
        return False
