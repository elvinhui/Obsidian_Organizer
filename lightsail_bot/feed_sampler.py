"""Douyin recommendation feed sampler & classifier (measurement only, zero washing logic).

Samples the first ~50 items from Douyin's recommendation feed using douyin_auth.json
without clicking into videos or dwelling, classifies each item into:
- 6 target categories: finance, business_history, cognition, politics, history, ai_history
- neutral (including conspiracy-narrative downgrades)
- distraction (thirst-trap, e-commerce/live-selling, skits, gaming, livestream clips)
- unknown (items whose title/tags could not be extracted)

Two-stage classification:
1. Rule-based classification first (fast, deterministic).
2. Uncertain items sent in one batch to Gemini; each item records its decision source
   ('rule' | 'gemini' | 'unknown').

Persists daily snapshots in SQLite `feed_samples` table (same-day re-sampling overwrites).
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import datetime
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

import requests
from dotenv import load_dotenv

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ, HabitStore, now_sg, resolve_habit_db_path, today_sg_str

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Categories & rules
# ---------------------------------------------------------------------------
TARGET_CATEGORIES: tuple[str, ...] = (
    "finance",
    "business_history",
    "cognition",
    "politics",
    "history",
    "ai_history",
)

ALL_CATEGORIES: tuple[str, ...] = TARGET_CATEGORIES + ("neutral", "distraction", "unknown")

CATEGORY_LABELS: dict[str, str] = {
    "finance": "财商",
    "business_history": "商业史",
    "cognition": "认知",
    "politics": "政治",
    "history": "历史",
    "ai_history": "AI史",
    "neutral": "中性",
    "distraction": "分心",
    "unknown": "未知",
}

MIN_WEEKLY_VALID_SAMPLES = 30
DEFAULT_SAMPLE_LIMIT = 50
DEFAULT_MAX_DURATION_SEC = 180
DEFAULT_STEP_TIMEOUT_SEC = 3.0
DEFAULT_MAX_CONSECUTIVE_MISSES = 5
DEFAULT_GEMINI_TIMEOUT_SEC = 30.0

# Titles containing conspiracy-style clickbait/narrative markers are downgraded to 'neutral'
CONSPIRACY_MARKERS: tuple[str, ...] = (
    "真相",
    "操控",
    "觉醒",
    "阴谋",
    "细思极恐",
    "背后黑手",
    "幕后黑手",
    "不让你知道",
    "被隐瞒",
    "资本做局",
    "收割全人类",
    "深层政府",
    "共济会",
    "光明会",
    "惊天秘密",
    "绝密内幕",
    "全都是骗局",
)

# Short-drama / time-travel / xianxia / episodic fiction markers -> always 'distraction' (never 'history')
SHORT_DRAMA_MARKERS: tuple[str, ...] = (
    "穿越",
    "仙侠",
    "修仙",
    "仙道",
    "短剧",
    "爽剧",
    "霸总",
    "合集纯享版",
    "纯享版",
    "ai大电影",
    "ai短剧",
    "虚构演绎",
    "全片由即梦",
)

EPISODE_DRAMA_RE = re.compile(r"第\s*[0-9一二三四五六七八九十百千]+\s*集")

# AI tool review / tutorial markers -> downgrade AI tool videos to 'neutral' (not 'ai_history')
AI_TOOL_REVIEW_MARKERS: tuple[str, ...] = (
    "实测",
    "测评",
    "教程",
    "保姆级",
    "提示词",
    "prompt",
    "一键生成",
    "一句话生成",
    "一句话出",
    "配音",
    "音效",
    "bgm",
    "即梦",
    "可灵",
    "suno",
    "midjourney",
    "剪映",
    "工作流",
    "插件",
    "超好用",
    "工具推荐",
    "ai工具",
    "免费用",
)

AI_MENTION_MARKERS: tuple[str, ...] = (
    "ai",
    "大模型",
    "llm",
    "gpt",
    "claude",
    "gemini",
    "seedaudio",
    "人工智能",
)

AI_HISTORY_STRONG_MARKERS: tuple[str, ...] = (
    "ai史",
    "人工智能史",
    "ai发展史",
    "ai演进",
    "图灵",
    "辛顿",
    "deepmind",
    "alphago",
    "芯片史",
    "半导体史",
    "计算机史",
    "科技史",
    "产业变迁",
    "重新定价",
    "技术革命",
)

RULE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "finance": (
        "财商",
        "理财",
        "投资",
        "复利",
        "资产配置",
        "现金流",
        "定投",
        "指数基金",
        "etf",
        "股票",
        "股息",
        "分红",
        "巴菲特",
        "芒格",
        "估值",
        "财务自由",
        "被动收入",
        "负债",
        "储蓄",
        "攒钱",
        "消费主义",
        "穷爸爸",
        "富爸爸",
        "资产负债表",
        "税务规划",
    ),
    "business_history": (
        "货币起源",
        "金融史",
        "公司兴衰",
        "商业人物",
        "商业史",
        "商业知识",
        "商业模式",
        "商业思维",
        "商业逻辑",
        "护城河",
        "供应链",
        "品牌史",
        "创业史",
        "华尔街",
        "美联储",
        "布雷顿森林",
        "金本位",
        "郁金香泡沫",
        "次贷危机",
        "东印度公司",
        "洛克菲勒",
        "摩根",
        "罗斯柴尔德",
        "稻盛和夫",
        "乔布斯",
        "贝索斯",
        "任正非",
        "张一鸣",
        "垄断",
        "金融危机",
        "资本市场",
        "商业案例",
        "财报分析",
        "经济学",
        "宏观经济",
    ),
    "cognition": (
        "认知",
        "思维模型",
        "批判性思维",
        "第一性原理",
        "系统思维",
        "元认知",
        "认知偏差",
        "心理学",
        "心智",
        "逻辑思维",
        "决策",
        "纳瓦尔",
        "深度思考",
        "底层逻辑",
        "费曼",
        "刻意练习",
        "习惯养成",
        "专注力",
        "多巴胺",
        "情绪管理",
        "斯多葛",
        "哲学",
        "复盘",
        "自我提升",
        "脑科学",
        "心气",
        "心力",
        "内耗",
        "人生低谷",
        "自我校准",
        "成长思维",
    ),
    "politics": (
        "地缘政治",
        "国际关系",
        "政策解读",
        "宏观政策",
        "央行政策",
        "外交政策",
        "大国博弈",
        "地缘冲突",
        "贸易战",
        "关税",
        "经济制裁",
        "联合国",
        "北约",
        "欧盟",
        "中东局势",
        "俄乌",
        "政经",
        "时政",
        "国际局势",
        "白宫",
        "国会法案",
    ),
    "history": (
        "历史",
        "朝代",
        "秦汉",
        "唐宋",
        "明清",
        "近代史",
        "世界史",
        "中国史",
        "二战",
        "一战",
        "冷战",
        "罗马帝国",
        "战争史",
        "文明史",
        "史记",
        "资治通鉴",
        "考古",
        "文物",
        "古人",
        "皇帝",
        "王朝",
        "兴亡",
        "历史人物",
        "大明",
        "大唐",
        "三国",
    ),
    "ai_history": (
        "ai史",
        "人工智能史",
        "ai发展史",
        "ai演进",
        "transformer",
        "图灵",
        "辛顿",
        "deepmind",
        "alphago",
        "芯片史",
        "半导体史",
        "计算机史",
        "科技史",
        "产业变迁",
        "大模型演进",
        "算力革命",
        "ai重新定价",
    ),
    "distraction": (
        "擦边",
        "性感",
        "颜值",
        "美女",
        "热舞",
        "扭腰",
        "丝袜",
        "泳装",
        "纯欲",
        "御姐",
        "甜妹",
        "带货",
        "好物推荐",
        "直播间",
        "抢购",
        "优惠券",
        "9块9",
        "种草",
        "闭眼入",
        "橱窗",
        "段子",
        "搞笑",
        "沙雕",
        "整蛊",
        "恶搞",
        "反转剧情",
        "短剧",
        "爽剧",
        "霸总",
        "游戏",
        "王者荣耀",
        "和平精英",
        "原神",
        "英雄联盟",
        "lol",
        "吃鸡",
        "csgo",
        "直播切片",
        "切片",
        "连麦",
        "pk惩罚",
        "八卦",
        "吃瓜",
        "塌房",
        "明星",
        "综艺",
        "恋综",
    ),
}

CAPTCHA_TEXT_SIGNATURES: tuple[str, ...] = (
    "安全验证",
    "请完成下列验证",
    "拖动滑块",
    "滑块验证",
    "拼图验证",
    "点选验证",
    "vc-captcha",
)

CAPTCHA_DOM_SELECTOR = (
    '#captcha_container, .captcha_verify_container, '
    'iframe[src*="verify"], iframe[src*="captcha"]'
)

CAPTCHA_URL_SIGNATURES: tuple[str, ...] = (
    "verifycenter",
    "/verify",
    "captcha",
)

LOGIN_EXPIRED_SIGNATURES: tuple[str, ...] = (
    "登录后即可",
    "扫码登录",
    "验证码登录",
    "密码登录",
    "登录查看更多",
)


class FeedAuthOrCaptchaError(RuntimeError):
    """Raised when Douyin presents a CAPTCHA or login-expired gate (stop immediately, no retry)."""

    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind  # 'captcha' | 'login_expired' | 'missing_auth'
        self.detail = detail
        super().__init__(f"{kind}: {detail}" if detail else kind)


def has_conspiracy_narrative(title: str) -> bool:
    """Return True if title contains conspiracy-narrative markers (e.g. 真相/操控/觉醒)."""
    if not title:
        return False
    lowered = title.lower()
    return any(marker in lowered for marker in CONSPIRACY_MARKERS)


def is_short_drama(title: str, tags: list[str] | None = None) -> bool:
    """Return True if title/tags mark a short drama, time-travel, xianxia, or episodic fiction ('第x集')."""
    combined = f"{title or ''} {' '.join(tags or [])}".lower()
    if any(marker in combined for marker in SHORT_DRAMA_MARKERS):
        return True
    if EPISODE_DRAMA_RE.search(title or ""):
        return True
    return False


def is_ai_tool_review(title: str, tags: list[str] | None = None) -> bool:
    """Return True if item is an AI tool review/tutorial rather than AI history/industry shift."""
    combined = f"{title or ''} {' '.join(tags or [])}".lower()
    if any(h in combined for h in AI_HISTORY_STRONG_MARKERS):
        return False
    has_ai = any(m in combined for m in AI_MENTION_MARKERS)
    has_tool = any(t in combined for t in AI_TOOL_REVIEW_MARKERS)
    return has_ai and has_tool


def classify_item_by_rules(item: dict[str, Any]) -> tuple[str | None, str]:
    """Classify a single feed item by deterministic rules.

    Returns:
    - ('unknown', 'unknown') when title and tags are both empty/unreadable.
    - ('neutral', 'rule') when title has conspiracy markers (真相/操控/觉醒 etc.) or is an AI tool review/tutorial.
    - ('distraction', 'rule') when item is a short drama / xianxia / time-travel / episodic '第x集'.
    - (category, 'rule') when a single clear rule category matches.
    - (None, 'uncertain') when rules cannot decide confidently (candidate for Gemini batch).
    """
    title = str(item.get("title") or "").strip()
    raw_tags = item.get("tags") or []
    tags = [str(t).strip() for t in raw_tags if str(t).strip()]

    if not title and not tags:
        return "unknown", "unknown"

    if has_conspiracy_narrative(title):
        return "neutral", "rule"

    if is_short_drama(title, tags):
        return "distraction", "rule"

    if is_ai_tool_review(title, tags):
        return "neutral", "rule"

    combined = f"{title} {' '.join(tags)}".lower()
    scores: dict[str, int] = {}
    for cat, keywords in RULE_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in combined)
        if hits > 0:
            scores[cat] = hits

    if not scores:
        return None, "uncertain"

    # If distraction matches and no target matches -> distraction
    if "distraction" in scores and len(scores) == 1:
        return "distraction", "rule"

    # Pick unique highest-scoring category; if ambiguous tie, defer to Gemini
    max_score = max(scores.values())
    winners = [cat for cat, sc in scores.items() if sc == max_score]
    if len(winners) == 1:
        return winners[0], "rule"

    # Prefer more specific target over generic history/cognition when tied between business_history & history or ai_history & history
    if set(winners) == {"business_history", "history"}:
        return "business_history", "rule"
    if set(winners) == {"ai_history", "history"}:
        return "ai_history", "rule"

    return None, "uncertain"


def _classify_batch_with_gemini(
    items: list[dict[str, Any]],
    gemini_client: Any = None,
    model: str = "gemini-3.5-flash",
    timeout_sec: float = DEFAULT_GEMINI_TIMEOUT_SEC,
) -> tuple[dict[int, str], bool]:
    """Batch-classify uncertain items with Gemini under a strict wall-clock timeout.

    Returns ({index: category}, failed_or_timed_out).
    """
    if not items:
        return {}, False

    client = gemini_client
    if client is None:
        load_dotenv()
        if not os.getenv("GEMINI_API_KEY"):
            load_dotenv(os.path.join(BOT_DIR, ".env"))
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            logger.warning("GEMINI_API_KEY not set; uncertain feed items will be marked unknown.")
            return {}, True
        try:
            from google import genai
            client = genai.Client(api_key=api_key)
        except Exception as e:
            logger.warning(f"Failed to initialize Gemini client for feed_sampler: {e}")
            return {}, True

    payload = [
        {
            "idx": i,
            "title": str(it.get("title") or "")[:160],
            "author": str(it.get("author") or "")[:40],
            "tags": [str(t)[:30] for t in (it.get("tags") or [])[:8]],
        }
        for i, it in enumerate(items)
    ]

    prompt = (
        "你是一个抖音推荐流内容分类器。请将以下每条视频分类为且仅为一个类别：\n"
        "- finance（财商：理财、投资、复利、资产配置、现金流等）\n"
        "- business_history（商业知识与商业史：货币起源、金融史、公司兴衰、商业人物、商业模式等）\n"
        "- cognition（认知：思维模型、心理学、深度思考、方法论、哲学、心态励志/鸡汤成长等）\n"
        "- politics（政治：仅限严格的时政、地缘政治、国际关系、宏观政策与大国博弈；鸡汤励志不要归政治）\n"
        "- history（历史：真实中国史、世界史、朝代、战争史、考古等；穿越/仙侠/短剧/第x集不要归历史）\n"
        "- ai_history（AI史：仅限人工智能发展史、关键人物、算力/产业变迁与社会影响；AI工具实测/教程不要归AI史）\n"
        "- distraction（分心：擦边、带货、段子、搞笑、短剧、穿越、仙侠、第x集、合集纯享版、游戏、直播切片、娱乐八卦等）\n"
        "- neutral（中性：日常生活、美食、风景、新闻资讯、AI工具实测/教程、以及带「真相/操控/觉醒」等阴谋论叙事的内容）\n\n"
        "严格输出 JSON 对象，格式为 {\"0\": \"category\", \"1\": \"category\", ...}，不要输出任何额外解释。\n"
        f"视频列表：\n{json.dumps(payload, ensure_ascii=False)}"
    )

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(client.models.generate_content, model=model, contents=prompt)
        resp = future.result(timeout=timeout_sec)
        raw_text = (getattr(resp, "text", None) or "").strip()
        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
        raw_text = re.sub(r"\s*```$", "", raw_text)
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            return {}, True
        valid_gemini_cats = set(TARGET_CATEGORIES) | {"neutral", "distraction"}
        result: dict[int, str] = {}
        for k, v in parsed.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            cat = str(v or "").strip().lower()
            if cat in valid_gemini_cats and 0 <= idx < len(items):
                result[idx] = cat
        return result, False
    except FuturesTimeoutError:
        logger.warning(
            f"⏱️ Gemini batch classification timed out after {timeout_sec}s; "
            f"degrading {len(items)} uncertain items to unknown."
        )
        return {}, True
    except Exception as e:
        logger.warning(f"Gemini batch classification failed (degrading uncertain items to unknown): {e}")
        return {}, True
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def classify_feed_items(
    raw_items: list[dict[str, Any]],
    use_gemini: bool = True,
    gemini_client: Any = None,
    gemini_timeout_sec: float = DEFAULT_GEMINI_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """Classify a list of scraped feed items using rule-first + batch Gemini fallback (30s timeout).

    If Gemini times out or fails, rule-classified items are kept and uncertain items become 'unknown'.
    """
    classified: list[dict[str, Any]] = []
    uncertain_indices: list[int] = []
    uncertain_payload: list[dict[str, Any]] = []

    for item in raw_items:
        title = str(item.get("title") or "").strip()
        author = str(item.get("author") or "").strip()
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
        norm_item = {
            "title": title,
            "author": author,
            "tags": tags,
            "category": "unknown",
            "source": "unknown",
        }
        cat, src = classify_item_by_rules(norm_item)
        if cat is not None:
            norm_item["category"] = cat
            norm_item["source"] = src
        else:
            uncertain_indices.append(len(classified))
            uncertain_payload.append(norm_item)
        classified.append(norm_item)

    if use_gemini and uncertain_payload:
        gemini_results, failed = _classify_batch_with_gemini(
            uncertain_payload,
            gemini_client=gemini_client,
            timeout_sec=gemini_timeout_sec,
        )
        for batch_idx, orig_idx in enumerate(uncertain_indices):
            item = classified[orig_idx]
            g_cat = gemini_results.get(batch_idx) if not failed else None
            if g_cat:
                if has_conspiracy_narrative(item["title"]):
                    item["category"] = "neutral"
                    item["source"] = "rule"
                else:
                    item["category"] = g_cat
                    item["source"] = "gemini"
            else:
                item["category"] = "unknown"
                item["source"] = "unknown"
    elif uncertain_indices:
        for orig_idx in uncertain_indices:
            classified[orig_idx]["category"] = "unknown"
            classified[orig_idx]["source"] = "unknown"

    return classified


def _resolve_effective_category(item: dict[str, Any]) -> str:
    """Resolve effective 9-way category from item supporting both legacy and {category, subcategory} schema."""
    cat = str(item.get("category") or "").strip().lower()
    sub = str(item.get("subcategory") or "").strip().lower()
    if cat == "target" and sub in TARGET_CATEGORIES:
        return sub
    if cat in ALL_CATEGORIES:
        return cat
    if sub in TARGET_CATEGORIES:
        return sub
    return "unknown"


def to_export_item(item: dict[str, Any]) -> dict[str, Any]:
    """Convert classified item into export JSON schema: {title, author, tags, category, subcategory, source}."""
    eff = _resolve_effective_category(item)
    if eff in TARGET_CATEGORIES:
        top_cat = "target"
        sub_cat = eff
    else:
        top_cat = eff
        sub_cat = ""
    return {
        "title": str(item.get("title") or "").strip(),
        "author": str(item.get("author") or "").strip(),
        "tags": [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()],
        "category": top_cat,
        "subcategory": sub_cat,
        "source": str(item.get("source") or "unknown"),
    }


def export_sample_json(
    sample_date: str,
    items: list[dict[str, Any]],
    json_path: str,
    sampled_at: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Write classified feed sample to JSON file with {sample_date, sampled_at, items}."""
    ts = (sampled_at.astimezone(SG_TZ) if sampled_at else now_sg()).isoformat()
    payload = {
        "sample_date": sample_date,
        "sampled_at": ts,
        "items": [to_export_item(it) for it in items],
    }
    parent = os.path.dirname(os.path.abspath(json_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload


def import_sample_json(
    json_path: str,
    db_path: str | None = None,
    classify_uncertain: bool = False,
) -> dict[str, Any]:
    """Import a sample JSON file and upsert ONLY its sample_date row into SQLite feed_samples.

    When classify_uncertain=True (e.g. on Lightsail where GEMINI_API_KEY is active), any items
    with non-empty title still marked unknown are batch-classified with Gemini (30s timeout) first.
    """
    with open(json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict) or not payload.get("sample_date"):
        raise ValueError(f"Invalid feed sample JSON: {json_path}")
    sample_date = str(payload["sample_date"]).strip()
    raw_items = payload.get("items") or []
    if classify_uncertain and raw_items:
        to_reclassify_idx = [
            i for i, it in enumerate(raw_items)
            if _resolve_effective_category(it) == "unknown"
            and (str(it.get("title") or "").strip() or it.get("tags"))
        ]
        if to_reclassify_idx:
            sub_raw = [raw_items[i] for i in to_reclassify_idx]
            sub_cls = classify_feed_items(sub_raw, use_gemini=True)
            for idx, cls_it in zip(to_reclassify_idx, sub_cls):
                raw_items[idx] = to_export_item(cls_it)

    sampled_at_dt: datetime.datetime | None = None
    if payload.get("sampled_at"):
        try:
            sampled_at_dt = datetime.datetime.fromisoformat(str(payload["sampled_at"]))
        except Exception:
            sampled_at_dt = None
    store = FeedSampleStore(db_path=db_path)
    saved = store.save_sample(sample_date=sample_date, items=raw_items, sampled_at=sampled_at_dt)
    summary = summarize_classified_items(raw_items)
    return {
        "ok": True,
        "sample_date": sample_date,
        "summary": summary,
        "record": saved,
    }


def summarize_classified_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute counts and percentages from classified items."""
    counts: dict[str, int] = {cat: 0 for cat in ALL_CATEGORIES}
    sources: dict[str, int] = {"rule": 0, "gemini": 0, "unknown": 0}
    for it in items:
        cat = _resolve_effective_category(it)
        counts[cat] += 1
        src = it.get("source", "unknown")
        sources[src] = sources.get(src, 0) + 1

    total = len(items)
    unknown = counts["unknown"]
    valid = total - unknown
    target_total = sum(counts[c] for c in TARGET_CATEGORIES)
    distraction = counts["distraction"]
    neutral = counts["neutral"]

    target_pct = round(target_total / valid * 100.0, 1) if valid > 0 else 0.0
    distraction_pct = round(distraction / valid * 100.0, 1) if valid > 0 else 0.0
    by_target_pct = {
        c: (round(counts[c] / valid * 100.0, 1) if valid > 0 else 0.0)
        for c in TARGET_CATEGORIES
    }

    return {
        "total_count": total,
        "valid_count": valid,
        "unknown_count": unknown,
        "target_count": target_total,
        "neutral_count": neutral,
        "distraction_count": distraction,
        "counts": counts,
        "sources": sources,
        "target_pct": target_pct,
        "distraction_pct": distraction_pct,
        "by_target_pct": by_target_pct,
    }


# ---------------------------------------------------------------------------
# SQLite persistence (`feed_samples` table)
# ---------------------------------------------------------------------------
class FeedSampleStore:
    """SQLite persistence for Douyin feed_samples (same-day upsert overwrites)."""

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
                CREATE TABLE IF NOT EXISTS feed_samples (
                    sample_date            TEXT PRIMARY KEY,
                    sampled_at             TEXT NOT NULL,
                    total_count            INTEGER NOT NULL,
                    valid_count            INTEGER NOT NULL,
                    unknown_count          INTEGER NOT NULL,
                    target_count           INTEGER NOT NULL,
                    finance_count          INTEGER NOT NULL DEFAULT 0,
                    business_history_count INTEGER NOT NULL DEFAULT 0,
                    cognition_count        INTEGER NOT NULL DEFAULT 0,
                    politics_count         INTEGER NOT NULL DEFAULT 0,
                    history_count          INTEGER NOT NULL DEFAULT 0,
                    ai_history_count       INTEGER NOT NULL DEFAULT 0,
                    neutral_count          INTEGER NOT NULL DEFAULT 0,
                    distraction_count      INTEGER NOT NULL DEFAULT 0,
                    items_json             TEXT NOT NULL DEFAULT '[]'
                );
                """
            )

    def save_sample(
        self,
        sample_date: str,
        items: list[dict[str, Any]],
        sampled_at: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Save classified sample for sample_date. Re-sampling on the same day overwrites."""
        summary = summarize_classified_items(items)
        counts = summary["counts"]
        ts = (sampled_at.astimezone(SG_TZ) if sampled_at else now_sg()).isoformat()
        items_json = json.dumps(items, ensure_ascii=False)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO feed_samples (
                    sample_date, sampled_at, total_count, valid_count, unknown_count,
                    target_count, finance_count, business_history_count, cognition_count,
                    politics_count, history_count, ai_history_count,
                    neutral_count, distraction_count, items_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sample_date) DO UPDATE SET
                    sampled_at = excluded.sampled_at,
                    total_count = excluded.total_count,
                    valid_count = excluded.valid_count,
                    unknown_count = excluded.unknown_count,
                    target_count = excluded.target_count,
                    finance_count = excluded.finance_count,
                    business_history_count = excluded.business_history_count,
                    cognition_count = excluded.cognition_count,
                    politics_count = excluded.politics_count,
                    history_count = excluded.history_count,
                    ai_history_count = excluded.ai_history_count,
                    neutral_count = excluded.neutral_count,
                    distraction_count = excluded.distraction_count,
                    items_json = excluded.items_json
                """,
                (
                    sample_date,
                    ts,
                    summary["total_count"],
                    summary["valid_count"],
                    summary["unknown_count"],
                    summary["target_count"],
                    counts["finance"],
                    counts["business_history"],
                    counts["cognition"],
                    counts["politics"],
                    counts["history"],
                    counts["ai_history"],
                    counts["neutral"],
                    counts["distraction"],
                    items_json,
                ),
            )
        return self.get_sample(sample_date) or {}

    def get_sample(self, sample_date: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM feed_samples WHERE sample_date = ?",
                (sample_date,),
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        try:
            data["items"] = json.loads(data.get("items_json") or "[]")
        except Exception:
            data["items"] = []
        return data

    def _aggregate_range(self, start_str: str, end_str: str) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sample_date, total_count, valid_count, unknown_count,
                       target_count, finance_count, business_history_count,
                       cognition_count, politics_count, history_count, ai_history_count,
                       neutral_count, distraction_count
                FROM feed_samples
                WHERE sample_date >= ? AND sample_date <= ?
                ORDER BY sample_date ASC
                """,
                (start_str, end_str),
            ).fetchall()

        agg = {
            "sample_days": len(rows),
            "total_count": 0,
            "valid_count": 0,
            "unknown_count": 0,
            "target_count": 0,
            "neutral_count": 0,
            "distraction_count": 0,
            "by_target": {c: 0 for c in TARGET_CATEGORIES},
        }
        for r in rows:
            agg["total_count"] += int(r["total_count"])
            agg["valid_count"] += int(r["valid_count"])
            agg["unknown_count"] += int(r["unknown_count"])
            agg["target_count"] += int(r["target_count"])
            agg["neutral_count"] += int(r["neutral_count"])
            agg["distraction_count"] += int(r["distraction_count"])
            for c in TARGET_CATEGORIES:
                agg["by_target"][c] += int(r[f"{c}_count"])

        valid = agg["valid_count"]
        agg["sufficient"] = valid >= MIN_WEEKLY_VALID_SAMPLES
        if agg["sufficient"]:
            agg["target_pct"] = round(agg["target_count"] / valid * 100.0, 1)
            agg["distraction_pct"] = round(agg["distraction_count"] / valid * 100.0, 1)
            agg["by_target_pct"] = {
                c: round(agg["by_target"][c] / valid * 100.0, 1)
                for c in TARGET_CATEGORIES
            }
        else:
            agg["target_pct"] = None
            agg["distraction_pct"] = None
            agg["by_target_pct"] = None
        return agg

    def get_weekly_feed_stats(self, ref_date: datetime.date | None = None) -> dict[str, Any]:
        """Aggregate this ISO week and previous ISO week feed_samples."""
        target = ref_date or now_sg().date()
        this_week = HabitStore.get_week_dates(target)
        prev_week = HabitStore.get_week_dates(target - datetime.timedelta(days=7))

        cur = self._aggregate_range(
            this_week[0].strftime("%Y-%m-%d"),
            this_week[-1].strftime("%Y-%m-%d"),
        )
        prev = self._aggregate_range(
            prev_week[0].strftime("%Y-%m-%d"),
            prev_week[-1].strftime("%Y-%m-%d"),
        )
        return {"current": cur, "previous": prev}

    def format_weekly_summary_line(self, ref_date: datetime.date | None = None) -> str:
        """Render the single-line weekly summary for Sunday 16:00 digest."""
        stats = self.get_weekly_feed_stats(ref_date)
        cur = stats["current"]
        prev = stats["previous"]

        if not cur["sufficient"]:
            return (
                f"• 推荐流测量：样本不足（本周有效 {cur['valid_count']} 条 < {MIN_WEEKLY_VALID_SAMPLES} 条，不计占比）"
            )

        sub_parts = [
            f"{CATEGORY_LABELS[c]} {cur['by_target_pct'][c]}%"
            for c in TARGET_CATEGORIES
        ]
        sub_str = " / ".join(sub_parts)

        if prev["sufficient"]:
            diff_t = round(cur["target_pct"] - prev["target_pct"], 1)
            diff_d = round(cur["distraction_pct"] - prev["distraction_pct"], 1)
            wow_str = (
                f"，较上周 目标 {diff_t:+.1f}pp / 分心 {diff_d:+.1f}pp"
            )
        else:
            wow_str = "（上周样本不足，暂无对比）"

        return (
            f"• 推荐流目标 {cur['target_pct']}%（{sub_str}）"
            f"/ 分心 {cur['distraction_pct']}%{wow_str}"
        )


# ---------------------------------------------------------------------------
# Telegram notification (single alert on captcha / login expiry)
# ---------------------------------------------------------------------------
def _notify_telegram_once(text: str) -> bool:
    """Send a single Telegram alert using TELEGRAM_BOT_TOKEN + chat_id."""
    try:
        load_dotenv()
        if not os.getenv("TELEGRAM_BOT_TOKEN"):
            load_dotenv(os.path.join(BOT_DIR, ".env"))
        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            logger.error("feed_sampler: TELEGRAM_BOT_TOKEN not found; cannot notify.")
            return False

        chat_id = (os.getenv("TELEGRAM_CHAT_ID") or os.getenv("CHAT_ID") or "").strip().strip('"')
        if not chat_id:
            reg_path = os.path.join(BOT_DIR, "registered_users.json")
            if os.path.exists(reg_path):
                with open(reg_path, "r", encoding="utf-8") as f:
                    users = json.load(f)
                if isinstance(users, list) and users:
                    chat_id = str(users[0])
        if not chat_id:
            logger.error("feed_sampler: no Telegram chat_id found; cannot notify.")
            return False

        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        return resp.ok
    except Exception as e:
        logger.error(f"feed_sampler: failed to send Telegram alert: {e}")
        return False


# ---------------------------------------------------------------------------
# Playwright Douyin recommendation feed scraper (no click, no dwell, fast scroll)
# ---------------------------------------------------------------------------
def _extract_hashtags(text: str) -> list[str]:
    return [m.strip() for m in re.findall(r"#([^\s#@]+)", text or "") if m.strip()]


def _clean_dom_title(title: str, author: str = "") -> str:
    """Strip '@author · 19小时前' header lines from DOM-extracted descriptions so dedup matches API items."""
    lines = [ln.strip() for ln in (title or "").splitlines() if ln.strip()]
    while lines:
        first = lines[0]
        if first.startswith("@") or first.startswith("·") or first == author or re.match(r"^\d+人共创$", first):
            lines.pop(0)
            continue
        break
    return "\n".join(lines).strip()


def _dedup_fingerprint(title: str, author: str) -> str:
    core = re.sub(r"\s+", "", _clean_dom_title(title, author))[:30]
    a = re.sub(r"\s+", "", author or "")
    if not core and not a:
        return ""
    return f"{a}::{core}"


def _parse_aweme_list(aweme_list: list[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for aw in aweme_list or []:
        if not isinstance(aw, dict):
            continue
        aweme_id = str(aw.get("aweme_id") or "").strip()
        desc = str(aw.get("desc") or "").strip()
        author_obj = aw.get("author") or {}
        author = str(author_obj.get("nickname") or "").strip() if isinstance(author_obj, dict) else ""
        tags: list[str] = []
        for extra in aw.get("text_extra") or []:
            if isinstance(extra, dict):
                ht = str(extra.get("hashtag_name") or "").strip()
                if ht and ht not in tags:
                    tags.append(ht)
        for ht in _extract_hashtags(desc):
            if ht not in tags:
                tags.append(ht)
        items.append(
            {
                "id": aweme_id,
                "title": desc,
                "author": author,
                "tags": tags,
            }
        )
    return items


async def _save_captcha_debug_artifacts(
    page: Any,
    logs_dir: str | None = None,
    now: datetime.datetime | None = None,
) -> tuple[str | None, str | None]:
    """Save screenshot and first 2000 chars of HTML to lightsail_bot/logs/captcha_debug_<ts>.png/.html."""
    target_dir = logs_dir or os.path.join(BOT_DIR, "logs")
    os.makedirs(target_dir, exist_ok=True)
    ts = (now.astimezone(SG_TZ) if now else now_sg()).strftime("%Y%m%d_%H%M%S")
    png_path = os.path.join(target_dir, f"captcha_debug_{ts}.png")
    html_path = os.path.join(target_dir, f"captcha_debug_{ts}.html")

    saved_png: str | None = None
    saved_html: str | None = None
    try:
        await page.screenshot(path=png_path)
        saved_png = png_path
    except Exception as e:
        logger.warning(f"Failed to save captcha debug screenshot: {e}")

    try:
        html_content = await page.content()
        with open(html_path, "w", encoding="utf-8") as f:
            f.write((html_content or "")[:2000])
        saved_html = html_path
    except Exception as e:
        logger.warning(f"Failed to save captcha debug HTML: {e}")

    return saved_png, saved_html


async def _detect_captcha_or_login_block(
    page: Any,
    collected_count: int,
) -> dict[str, str] | None:
    """Inspect page URL, DOM containers, and visible text for explicit captcha or blocking login wall.

    Broad words like '验证码' are intentionally excluded so '验证码登录' never false-triggers captcha.
    Returns dict {kind, matched_signal, title, url} or None.
    """
    try:
        url = str(getattr(page, "url", "") or "")
        url_lower = url.lower()
        try:
            page_title = str(await page.title() or "").strip()
        except Exception:
            page_title = ""

        for sig in CAPTCHA_URL_SIGNATURES:
            if sig in url_lower:
                return {
                    "kind": "captcha",
                    "matched_signal": f"url:{sig}",
                    "title": page_title,
                    "url": url,
                }

        matched_dom = await page.evaluate(
            """(sel) => {
                const nodes = Array.from(document.querySelectorAll(sel));
                for (const el of nodes) {
                    const idStr = (el.id || '').toLowerCase();
                    if (idStr.includes('nocaptcha')) continue;
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    const opacity = parseFloat(style.opacity || '1');
                    const visible = rect.width > 0 && rect.height > 0
                        && style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && opacity > 0;
                    if (!visible) continue;
                    const id = el.id ? '#' + el.id : '';
                    const cls = typeof el.className === 'string' && el.className.trim()
                        ? '.' + el.className.trim().split(/\\s+/).join('.')
                        : '';
                    return (el.tagName || 'EL').toLowerCase() + id + cls;
                }
                return '';
            }""",
            CAPTCHA_DOM_SELECTOR,
        )
        if matched_dom:
            return {
                "kind": "captcha",
                "matched_signal": f"dom:{matched_dom}",
                "title": page_title,
                "url": url,
            }

        body_text = await page.evaluate(
            "() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : '')"
        )
        lowered = (body_text or "").lower()
        for sig in CAPTCHA_TEXT_SIGNATURES:
            if sig in lowered:
                return {
                    "kind": "captcha",
                    "matched_signal": f"text:{sig}",
                    "title": page_title,
                    "url": url,
                }

        if collected_count == 0:
            for sig in LOGIN_EXPIRED_SIGNATURES:
                if sig in lowered:
                    return {
                        "kind": "login_expired",
                        "matched_signal": f"text:{sig}",
                        "title": page_title,
                        "url": url,
                    }
    except Exception:
        pass
    return None


async def _raise_if_blocked(
    page: Any,
    collected_count: int,
    logs_dir: str | None = None,
) -> None:
    """Check for captcha/login block; if triggered, log exact signal, save debug artifacts, and raise."""
    block = await _detect_captcha_or_login_block(page, collected_count)
    if not block:
        return
    png_path, html_path = await _save_captcha_debug_artifacts(page, logs_dir=logs_dir)
    detail = (
        f"signal={block['matched_signal']} | title={block['title']!r} | "
        f"url={block['url']} | png={png_path} | html={html_path}"
    )
    logger.warning(f"🚨 feed_sampler block detected ({block['kind']}): {detail}")
    raise FeedAuthOrCaptchaError(block["kind"], detail)


async def scrape_douyin_recommend_feed(
    auth_file: str,
    limit: int = DEFAULT_SAMPLE_LIMIT,
    max_duration_sec: float = DEFAULT_MAX_DURATION_SEC,
    step_timeout_sec: float = DEFAULT_STEP_TIMEOUT_SEC,
    max_consecutive_misses: int = DEFAULT_MAX_CONSECUTIVE_MISSES,
) -> list[dict[str, Any]]:
    """Open Douyin recommendation feed with douyin_auth.json, quickly scroll to capture up to
    `limit` items (title/author/tags) without clicking or dwelling.

    Guardrails:
    - Total wall-clock cap: max_duration_sec (default 180s); returns collected items on timeout.
    - Per-step wait/action cap: step_timeout_sec (default 3s).
    - Stops early after max_consecutive_misses (default 5) consecutive steps with no new title.
    - Raises FeedAuthOrCaptchaError immediately on captcha/login failure (no retry).
    """
    if not os.path.exists(auth_file):
        raise FeedAuthOrCaptchaError("missing_auth", f"找不到登录态文件: {auth_file}")

    from playwright.async_api import async_playwright

    stealth_cls = None
    try:
        from playwright_stealth import Stealth
        stealth_cls = Stealth
    except ImportError:
        logger.warning("playwright_stealth not installed; continuing with standard Chromium flags.")

    deadline = time.monotonic() + max_duration_sec
    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_fps: set[str] = set()

    def _add_items(candidates: list[dict[str, Any]]) -> None:
        for it in candidates:
            if len(collected) >= limit:
                break
            raw_title = it.get("title", "")
            author = it.get("author", "")
            clean_title = _clean_dom_title(raw_title, author)
            key = it.get("id") or ""
            fp = _dedup_fingerprint(clean_title, author)
            if key and key in seen_ids:
                continue
            if fp and fp in seen_fps:
                continue
            if key:
                seen_ids.add(key)
            if fp:
                seen_fps.add(fp)
            collected.append(
                {
                    "title": clean_title,
                    "author": author,
                    "tags": it.get("tags", []),
                }
            )

    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-breakpad",
        "--disable-component-update",
        "--disable-features=Translate,OptimizationHints,MediaRouter",
    ]
    if sys.platform != "win32":
        # Low-memory VPS caps only on Linux nano instances; never starve desktop Windows V8 heap
        launch_args.extend(["--renderer-process-limit=1", "--js-flags=--max-old-space-size=128"])

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=launch_args,
        )
        try:
            context = await browser.new_context(
                storage_state=auth_file,
                viewport={"width": 1280, "height": 720},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
                ),
            )
            page = await context.new_page()
            if stealth_cls is not None:
                await stealth_cls().apply_stealth_async(page)

            # Only abort heavy media on low-RAM Linux VPS; on desktop Windows, aborting media puts xgplayer in error state and blocks ArrowDown
            if sys.platform != "win32":
                async def _block_heavy_media(route: Any) -> None:
                    try:
                        rtype = route.request.resource_type
                        url = (route.request.url or "").lower()
                        if rtype in ("media", "font") or ".mp4" in url or ".m3u8" in url or "video/tos" in url:
                            await route.abort()
                            return
                    except Exception:
                        pass
                    await route.continue_()

                await page.route("**/*", _block_heavy_media)

            collecting_active = False

            async def _on_response(response: Any) -> None:
                if not collecting_active:
                    return
                try:
                    url = response.url or ""
                    if not any(p in url for p in ("/aweme/v1/web/tab/feed", "/aweme/v1/web/feed", "/aweme/v1/web/module/feed")):
                        return
                    if response.status != 200:
                        return
                    data = await response.json()
                    if isinstance(data, dict) and isinstance(data.get("aweme_list"), list):
                        _add_items(_parse_aweme_list(data["aweme_list"]))
                except Exception:
                    pass

            page.on("response", _on_response)

            logger.info("🌐 Opening Douyin 推荐 feed directly (read-only fast scroll)...")
            collecting_active = True
            await page.goto(
                "https://www.douyin.com/?recommend=1&from_nav=1",
                wait_until="commit",
                timeout=45000,
            )

            # Wait up to 12s for initial 推荐 feed video or API items to appear
            for _ in range(12):
                has_active = False
                try:
                    has_active = bool(await page.query_selector('[data-e2e="feed-active-video"]'))
                except Exception:
                    pass
                if collected or has_active:
                    break
                await page.wait_for_timeout(1000)
                block = await _detect_captcha_or_login_block(page, collected_count=1)
                if block:
                    png_path, html_path = await _save_captcha_debug_artifacts(page)
                    detail = (
                        f"signal={block['matched_signal']} | title={block['title']!r} | "
                        f"url={block['url']} | png={png_path} | html={html_path}"
                    )
                    logger.warning(f"🚨 feed_sampler block detected ({block['kind']}): {detail}")
                    raise FeedAuthOrCaptchaError(block["kind"], detail)

            logger.info(f"📍 Recommend feed ready: url={page.url} | initial_items={len(collected)}")
            # Allow Douyin's React player 3s to hydrate, then focus the switch-next control once so ArrowDown works reliably
            await page.wait_for_timeout(3000)
            try:
                focus_btn = await asyncio.wait_for(
                    page.query_selector('[data-e2e="video-switch-next-arrow"], .xgplayer-playswitch-next'),
                    timeout=1.5,
                )
                if focus_btn is not None:
                    await asyncio.wait_for(focus_btn.click(timeout=1500), timeout=2.0)
            except Exception:
                pass
            await _raise_if_blocked(page, len(collected) + (1 if await page.query_selector('[data-e2e="feed-active-video"]') else 0))

            # Fast scroll without clicking or dwelling; bounded by 180s total, 3s/step, 5 consecutive misses
            stagnant_steps = 0
            last_seen_count = 0
            last_dom_fp = ""
            max_steps = limit + 25
            for step_idx in range(1, max_steps + 1):
                if len(collected) >= limit:
                    break
                if time.monotonic() >= deadline:
                    logger.warning(
                        f"⏱️ 采样达到总时长上限 ({max_duration_sec:.0f}s)，提前结束（已抓到 {len(collected)}/{limit} 条）。"
                    )
                    break

                # Extract currently visible active video card (3s timeout cap)
                cur_dom_fp = ""
                try:
                    dom_item = await asyncio.wait_for(
                        page.evaluate(
                            """() => {
                                const active = document.querySelector('[data-e2e="feed-active-video"]') || document;
                                const descEl = active.querySelector('[data-e2e="video-desc"], .video-info-detail, .arnSiSbK');
                                const authorEl = active.querySelector('[data-e2e="feed-video-nickname"], .account-name, .Nu66P_ba');
                                const title = descEl ? (descEl.innerText || '').trim() : '';
                                const author = authorEl ? (authorEl.innerText || '').trim().replace(/^@/, '') : '';
                                return { title, author };
                            }"""
                        ),
                        timeout=step_timeout_sec,
                    )
                    if isinstance(dom_item, dict):
                        t = str(dom_item.get("title") or "").strip()
                        a = str(dom_item.get("author") or "").strip()
                        cur_dom_fp = _dedup_fingerprint(t, a)
                        if t or a:
                            _add_items([{"id": "", "title": t, "author": a, "tags": _extract_hashtags(t)}])
                except asyncio.TimeoutError:
                    logger.warning(f"⚠️ 第 {step_idx} 步读取标题超时 ({step_timeout_sec}s)")
                except Exception:
                    pass

                dom_advanced = bool(cur_dom_fp) and cur_dom_fp != last_dom_fp
                if cur_dom_fp:
                    last_dom_fp = cur_dom_fp

                if len(collected) > last_seen_count:
                    last_seen_count = len(collected)
                    stagnant_steps = 0
                    logger.info(f"📥 采样进度：第 {len(collected)}/{limit} 条")
                elif dom_advanced:
                    # Feed advanced to next pre-fetched video from API batch; keep scrolling for next batch
                    stagnant_steps = 0
                else:
                    stagnant_steps += 1
                    logger.info(
                        f"⏭️ 第 {step_idx} 步未抓到新标题（连续未命中 {stagnant_steps}/{max_consecutive_misses}，当前 {len(collected)}/{limit} 条）"
                    )
                    if stagnant_steps >= max_consecutive_misses:
                        logger.warning(
                            f"🛑 连续 {max_consecutive_misses} 步未抓到新标题，提前结束采样（共 {len(collected)}/{limit} 条）。"
                        )
                        break

                if len(collected) >= limit or time.monotonic() >= deadline:
                    break

                # Advance to next feed item via ArrowDown (fast, no clicking into video, no dwelling)
                try:
                    await asyncio.wait_for(page.keyboard.press("ArrowDown"), timeout=1.5)
                except Exception:
                    try:
                        await asyncio.wait_for(page.mouse.wheel(0, 800), timeout=1.5)
                    except Exception:
                        pass
                await page.wait_for_timeout(950)

                try:
                    await asyncio.wait_for(_raise_if_blocked(page, len(collected)), timeout=step_timeout_sec)
                except asyncio.TimeoutError:
                    logger.warning(f"⚠️ 第 {step_idx} 步风控检测超时 ({step_timeout_sec}s)，继续下一步")

            await context.close()
        finally:
            await browser.close()

    return collected[:limit]


def resolve_auth_file(auth_file: str | None = None) -> str:
    """Resolve douyin_auth.json checking explicit path, lightsail_bot/, then repo root."""
    if auth_file:
        return auth_file
    bot_auth = os.path.join(BOT_DIR, "douyin_auth.json")
    if os.path.exists(bot_auth):
        return bot_auth
    repo_auth = os.path.join(os.path.dirname(BOT_DIR), "douyin_auth.json")
    if os.path.exists(repo_auth):
        return repo_auth
    return bot_auth


def save_raw_sample_json(
    sample_date: str,
    raw_items: list[dict[str, Any]],
    raw_path: str | None = None,
    sampled_at: datetime.datetime | None = None,
) -> str:
    """Persist raw scraped items to disk BEFORE classification so failed classification/sync can be rerun without re-scraping."""
    target = raw_path or os.path.join(BOT_DIR, "logs", f"raw_feed_{sample_date}.json")
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)
    ts = (sampled_at.astimezone(SG_TZ) if sampled_at else now_sg()).isoformat()
    payload = {
        "sample_date": sample_date,
        "sampled_at": ts,
        "raw_items": raw_items,
    }
    with open(target, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    logger.info(f"💾 原始采样已落盘 ({len(raw_items)} 条): {target}")
    return target


def classify_and_persist_raw_items(
    sample_date: str,
    raw_items: list[dict[str, Any]],
    db_path: str | None = None,
    use_gemini: bool = True,
    gemini_timeout_sec: float = DEFAULT_GEMINI_TIMEOUT_SEC,
    sampled_at: datetime.datetime | None = None,
    export_json_path: str | None = None,
    raw_json_path: str | None = None,
) -> dict[str, Any]:
    """Classify raw_items, export classified JSON if requested, and upsert into SQLite feed_samples."""
    current = sampled_at.astimezone(SG_TZ) if sampled_at else now_sg()
    classified = classify_feed_items(
        raw_items,
        use_gemini=use_gemini,
        gemini_timeout_sec=gemini_timeout_sec,
    )
    export_items = [to_export_item(it) for it in classified]
    if export_json_path:
        export_sample_json(sample_date, export_items, export_json_path, sampled_at=current)

    store = FeedSampleStore(db_path=db_path)
    saved = store.save_sample(sample_date=sample_date, items=export_items, sampled_at=current)
    summary = summarize_classified_items(export_items)
    sufficient = summary["valid_count"] >= MIN_WEEKLY_VALID_SAMPLES

    logger.info(
        f"📊 feed_sampler done ({sample_date}): total={summary['total_count']}, "
        f"valid={summary['valid_count']} (sufficient={sufficient}), unknown={summary['unknown_count']}, "
        f"target={summary['target_pct']}%, distraction={summary['distraction_pct']}%, "
        f"sources={summary['sources']}"
    )
    return {
        "ok": True,
        "sample_date": sample_date,
        "sufficient": sufficient,
        "summary": summary,
        "record": saved,
        "export_json_path": export_json_path,
        "raw_json_path": raw_json_path,
    }


def reclassify_from_raw_json(
    raw_json_path: str,
    db_path: str | None = None,
    use_gemini: bool = True,
    gemini_timeout_sec: float = DEFAULT_GEMINI_TIMEOUT_SEC,
    export_json_path: str | None = None,
) -> dict[str, Any]:
    """Re-run classification & persistence from a previously saved raw_feed_<date>.json without re-scraping."""
    with open(raw_json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    sample_date = str(payload["sample_date"]).strip()
    raw_items = payload.get("raw_items") or []
    sampled_at: datetime.datetime | None = None
    if payload.get("sampled_at"):
        try:
            sampled_at = datetime.datetime.fromisoformat(str(payload["sampled_at"]))
        except Exception:
            sampled_at = None
    return classify_and_persist_raw_items(
        sample_date=sample_date,
        raw_items=raw_items,
        db_path=db_path,
        use_gemini=use_gemini,
        gemini_timeout_sec=gemini_timeout_sec,
        sampled_at=sampled_at,
        export_json_path=export_json_path,
        raw_json_path=raw_json_path,
    )


async def run_feed_sample(
    auth_file: str | None = None,
    db_path: str | None = None,
    limit: int = DEFAULT_SAMPLE_LIMIT,
    use_gemini: bool = True,
    notify_on_auth_error: bool = True,
    now: datetime.datetime | None = None,
    export_json_path: str | None = None,
    raw_json_path: str | None = None,
    max_duration_sec: float = DEFAULT_MAX_DURATION_SEC,
    step_timeout_sec: float = DEFAULT_STEP_TIMEOUT_SEC,
    max_consecutive_misses: int = DEFAULT_MAX_CONSECUTIVE_MISSES,
    gemini_timeout_sec: float = DEFAULT_GEMINI_TIMEOUT_SEC,
) -> dict[str, Any]:
    """End-to-end sample -> save raw JSON -> classify (30s Gemini cap) -> persist into SQLite feed_samples.

    On captcha or login expiry: stops immediately, notifies Telegram ONCE, never retries.
    """
    target_auth = resolve_auth_file(auth_file)
    current = now.astimezone(SG_TZ) if now else now_sg()
    sample_date = today_sg_str(current)

    try:
        raw_items = await scrape_douyin_recommend_feed(
            auth_file=target_auth,
            limit=limit,
            max_duration_sec=max_duration_sec,
            step_timeout_sec=step_timeout_sec,
            max_consecutive_misses=max_consecutive_misses,
        )
    except FeedAuthOrCaptchaError as e:
        logger.error(f"feed_sampler stopped immediately ({e.kind}): {e.detail}")
        if notify_on_auth_error:
            reason_cn = {
                "captcha": "触发抖音验证码",
                "login_expired": "抖音登录态已失效",
                "missing_auth": "缺少 douyin_auth.json",
            }.get(e.kind, e.kind)
            _notify_telegram_once(
                f"⚠️ 抖音推荐流采样已立即停止：{reason_cn}（不自动重试，请重新导出 douyin_auth.json）。"
            )
        return {"ok": False, "error": e.kind, "detail": e.detail, "sample_date": sample_date}

    # Always persist raw scraped items to disk BEFORE classification/sync
    saved_raw_path = save_raw_sample_json(
        sample_date=sample_date,
        raw_items=raw_items,
        raw_path=raw_json_path,
        sampled_at=current,
    )

    return classify_and_persist_raw_items(
        sample_date=sample_date,
        raw_items=raw_items,
        db_path=db_path,
        use_gemini=use_gemini,
        gemini_timeout_sec=gemini_timeout_sec,
        sampled_at=current,
        export_json_path=export_json_path,
        raw_json_path=saved_raw_path,
    )


def format_sync_confirmation_message(result: dict[str, Any]) -> str:
    """Format concise Telegram confirmation after local sample is synced into Lightsail habit.db."""
    s = result["summary"]
    if s["valid_count"] < MIN_WEEKLY_VALID_SAMPLES:
        return (
            f"⚠️ 抖音推荐流采样已同步（{result['sample_date']}）\n"
            f"• 样本不足：有效 {s['valid_count']} 条 < {MIN_WEEKLY_VALID_SAMPLES} 条（共 {s['total_count']} 条，unknown {s['unknown_count']}），不计占比。"
        )
    pcts = s["by_target_pct"]
    sub_parts = " / ".join(f"{CATEGORY_LABELS[c]} {pcts[c]}%" for c in TARGET_CATEGORIES)
    return (
        f"✅ 抖音推荐流采样已同步（{result['sample_date']}）\n"
        f"• 有效样本：{s['valid_count']} 条（共 {s['total_count']} 条，unknown {s['unknown_count']}）\n"
        f"• 目标总计：{s['target_pct']}%（{sub_parts}）\n"
        f"• 分心：{s['distraction_pct']}% | 中性：{round(s['neutral_count']/s['valid_count']*100, 1) if s['valid_count'] else 0.0}%"
    )


def sync_sample_json_to_lightsail(
    json_path: str,
    sample_date: str,
    host: str | None = None,
    key_path: str | None = None,
    remote_repo: str = "/home/ubuntu/Obsidian_Organizer",
) -> None:
    """SCP sample JSON to Lightsail /tmp, upsert into habit.db via SSH, delete remote temp file, and notify Telegram."""
    load_dotenv()
    target_host = (host or os.getenv("LIGHTSAIL_SSH_HOST") or "ubuntu@13.229.53.129").strip()
    repo_root = os.path.dirname(BOT_DIR)
    target_key = (
        key_path
        or os.getenv("LIGHTSAIL_SSH_KEY")
        or os.path.join(repo_root, "LightsailDefaultKey-ap-southeast-1.pem")
    )
    remote_tmp = f"/tmp/feed_sample_{sample_date}.json"

    ssh_opts = ["-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]
    if target_key and os.path.exists(target_key):
        ssh_opts = ["-i", target_key] + ssh_opts

    logger.info(f"📤 Uploading {json_path} -> {target_host}:{remote_tmp}")
    subprocess.run(
        ["scp", *ssh_opts, json_path, f"{target_host}:{remote_tmp}"],
        check=True,
    )

    remote_cmd = (
        f"cd {remote_repo} && "
        f"{remote_repo}/lightsail_bot/venv/bin/python lightsail_bot/feed_sampler.py "
        f"--import-json {remote_tmp} --classify-uncertain --delete-after-import --notify-sync"
    )
    logger.info(f"🔄 Upserting into Lightsail habit.db via SSH...")
    subprocess.run(
        ["ssh", *ssh_opts, target_host, remote_cmd],
        check=True,
    )
    logger.info("✅ Synced to Lightsail and cleaned remote temp file.")


def format_sample_report(result: dict[str, Any]) -> str:
    """Format a concise CLI/report summary of a single run_feed_sample() result."""
    if not result.get("ok"):
        return f"❌ 采样中止 ({result.get('error')}): {result.get('detail', '')}"
    s = result["summary"]
    counts = s["counts"]
    pcts = s["by_target_pct"]
    lines = [
        f"📊 抖音推荐流采样完成（{result['sample_date']}）",
        f"- 样本量：共 {s['total_count']} 条（有效 {s['valid_count']} / unknown {s['unknown_count']}）",
        f"- 判定来源：规则 {s['sources'].get('rule', 0)} / Gemini {s['sources'].get('gemini', 0)} / unknown {s['sources'].get('unknown', 0)}",
        f"- 目标总计：{s['target_count']} 条（{s['target_pct']}%）",
    ]
    for c in TARGET_CATEGORIES:
        lines.append(f"  · {CATEGORY_LABELS[c]}：{counts[c]} 条（{pcts[c]}%）")
    lines.append(f"- 中性：{s['neutral_count']} 条（{round(s['neutral_count']/s['valid_count']*100, 1) if s['valid_count'] else 0.0}%）")
    lines.append(f"- 分心：{s['distraction_count']} 条（{s['distraction_pct']}%）")
    return "\n".join(lines)


def _cli_main() -> None:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    parser = argparse.ArgumentParser(description="Douyin recommendation feed sampler & Lightsail sync")
    parser.add_argument("--limit", type=int, default=DEFAULT_SAMPLE_LIMIT, help="Max items to sample (default 50)")
    parser.add_argument("--export-json", default="", help="Optional path to export sample JSON")
    parser.add_argument("--import-json", default="", help="Import sample JSON and upsert into habit.db")
    parser.add_argument("--classify-uncertain", action="store_true", help="Run Gemini on unknown-with-title items during import")
    parser.add_argument("--delete-after-import", action="store_true", help="Delete JSON file after successful import")
    parser.add_argument("--notify-sync", action="store_true", help="Send Telegram confirmation after import")
    parser.add_argument("--sync-lightsail", action="store_true", help="Run local sample, export JSON, and sync to Lightsail")
    parser.add_argument("--reclassify-raw", default="", help="Re-classify & persist from saved raw_feed_<date>.json")
    parser.add_argument("--no-gemini", action="store_true", help="Disable Gemini fallback (rules only)")
    args = parser.parse_args()

    if args.import_json:
        res = import_sample_json(args.import_json, classify_uncertain=args.classify_uncertain)
        print(format_sample_report(res))
        if args.notify_sync:
            _notify_telegram_once(format_sync_confirmation_message(res))
        if args.delete_after_import and os.path.exists(args.import_json):
            os.remove(args.import_json)
        return

    tmp_json_path = args.export_json
    created_tmp = False
    if args.sync_lightsail and not tmp_json_path:
        fd, tmp_json_path = tempfile.mkstemp(prefix="feed_sample_", suffix=".json")
        os.close(fd)
        created_tmp = True

    try:
        if args.reclassify_raw:
            res = reclassify_from_raw_json(
                args.reclassify_raw,
                use_gemini=not args.no_gemini,
                export_json_path=tmp_json_path or None,
            )
        else:
            res = asyncio.run(
                run_feed_sample(
                    limit=args.limit,
                    use_gemini=not args.no_gemini,
                    export_json_path=tmp_json_path or None,
                )
            )
        print(format_sample_report(res))
        if args.sync_lightsail and res.get("ok") and tmp_json_path:
            if res["summary"]["valid_count"] >= MIN_WEEKLY_VALID_SAMPLES:
                sync_sample_json_to_lightsail(tmp_json_path, res["sample_date"])
            else:
                logger.warning(
                    f"⚠️ 有效样本不足 {MIN_WEEKLY_VALID_SAMPLES} 条（仅 {res['summary']['valid_count']} 条），"
                    f"仍同步记录到 Lightsail 并标注样本不足。"
                )
                sync_sample_json_to_lightsail(tmp_json_path, res["sample_date"])
    finally:
        if created_tmp and tmp_json_path and os.path.exists(tmp_json_path):
            try:
                os.remove(tmp_json_path)
            except Exception:
                pass


if __name__ == "__main__":
    _cli_main()
