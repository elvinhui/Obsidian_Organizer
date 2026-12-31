"""Tests for Task A: direct URL-to-card generation & immediate Telegram push."""

from __future__ import annotations

import asyncio
import datetime
import os
import sys

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BOT_DIR = os.path.join(REPO_ROOT, "lightsail_bot")
SRC_DIR = os.path.join(REPO_ROOT, "src")
for p in (REPO_ROOT, BOT_DIR, SRC_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_FOR_PYTEST_ONLY")
os.environ.setdefault("GEMINI_API_KEY", "test-gemini-key")
os.environ.setdefault("TELEGRAM_CHAT_ID", "111222")

import telegram_bot as tb  # noqa: E402
from src import telegram_notify as tn  # noqa: E402
from src import url_card_service as ucs  # noqa: E402


class FakeMessage:
    def __init__(self, text: str):
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text: str, **kwargs):
        self.replies.append(text)


class FakeChat:
    def __init__(self, chat_id: int = 111222):
        self.id = chat_id


class FakeUpdate:
    def __init__(self, text: str, chat_id: int = 111222):
        self.message = FakeMessage(text)
        self.effective_chat = FakeChat(chat_id)
        self.effective_user = None


class FakeContext:
    def __init__(self):
        self.user_data: dict = {}
        self.bot_data: dict = {}


def _setup_authorized(monkeypatch, chat_id: int = 111222):
    monkeypatch.setattr(tb, "get_allowed_chat_ids", lambda: {chat_id})
    monkeypatch.setattr(tb, "_is_quiz_inflight", lambda cid: False)

    async def _no_oq(cid, ctx):
        return None

    monkeypatch.setattr(tb, "_get_active_answering_oq", _no_oq)


def test_douyin_share_copy_triggers_direct_card_pipeline(monkeypatch, tmp_path):
    """Douyin share copy with embedded short URL goes straight to card generation (not classify_and_save)."""
    _setup_authorized(monkeypatch)
    db_path = str(tmp_path / "aura_memory.db")
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)

    classify_calls: list[str] = []
    pipeline_calls: list[tuple[str, int]] = []

    monkeypatch.setattr(tb, "classify_and_save", lambda t: classify_calls.append(t) or "认知提升.md")
    monkeypatch.setattr(
        tb,
        "_generate_and_push_url_card",
        lambda url, cid, raw_text="": (
            pipeline_calls.append((url, cid))
            or {"status": "pushed", "title": "反拖延启动法", "file_path": "/tmp/a.md"}
        ),
    )

    douyin_msg = "4.82 复制打开抖音，看看【某某的作品】如何5秒启动不拖延 https://v.douyin.com/iRNBho6u/ 07/14 r@E.oD"
    upd = FakeUpdate(douyin_msg)
    asyncio.run(tb.handle_text(upd, FakeContext()))

    assert pipeline_calls == [("https://v.douyin.com/iRNBho6u/", 111222)]
    assert classify_calls == []
    assert any("正在做卡片" in r for r in upd.message.replies)


def test_plain_url_triggers_direct_card_and_pushes_in_quiet_hours(monkeypatch, tmp_path):
    """Pure URL generates card and pushes via telegram_notify even at 02:30 SGT (quiet hours bypassed)."""
    _setup_authorized(monkeypatch)
    db_path = str(tmp_path / "aura_memory.db")
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_FOR_PYTEST_ONLY")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111222")

    card_file = tmp_path / "深度工作法.md"
    card_file.write_text("# 深度工作法\n\n## 核心概念\n专注产生复利。\n", encoding="utf-8")

    sent_payloads: list[dict] = []

    def fake_send_msg(token, chat_id, text, reply_markup=None):
        sent_payloads.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return True

    monkeypatch.setattr(tn, "_send_telegram_message", fake_send_msg)
    monkeypatch.setattr(
        ucs,
        "generate_card_for_url",
        lambda url, skills_dir=None, proxy=None: {
            "file_path": str(card_file),
            "title": "深度工作法",
            "card_data": {
                "title": "深度工作法",
                "category": "效率",
                "core_concepts": "深度专注 90 分钟块。",
                "action_sop": {"if_trigger": "开始写代码前", "then_checklist": ["关闭手机通知"]},
            },
            "source_url": url,
        },
    )

    quiet_time = datetime.datetime(2026, 12, 31, 2, 30, tzinfo=tn.SG_TZ)
    store = tn.PushedCardStore(db_path)

    classify_calls: list[str] = []
    monkeypatch.setattr(tb, "classify_and_save", lambda t: classify_calls.append(t) or "认知提升.md")
    monkeypatch.setattr(
        tb,
        "_generate_and_push_url_card",
        lambda url, cid, raw_text="": ucs.generate_and_push_card_for_url(
            url, store=store, chat_id=cid, now=quiet_time, raw_text=raw_text
        ),
    )

    upd = FakeUpdate("https://example.com/deep-work?utm_source=twitter")
    asyncio.run(tb.handle_text(upd, FakeContext()))

    assert classify_calls == []
    assert any("正在做卡片" in r for r in upd.message.replies)
    assert len(sent_payloads) == 1
    assert "深度工作法" in sent_payloads[0]["text"]
    buttons = sent_payloads[0]["reply_markup"]["inline_keyboard"][0]
    cb_data = [b["callback_data"] for b in buttons]
    assert any(c.startswith("card:read:") for c in cb_data)
    assert any(c.startswith("card:full:") for c in cb_data)
    assert any(c.startswith("card:quiz:") for c in cb_data)
    # Must NOT have been deferred
    assert store.get_deferred_cards() == []


def test_duplicate_url_replies_already_generated_without_regenerating(monkeypatch, tmp_path):
    """Sending an already-pushed URL replies '这张卡出过了' + original title, without regenerating or pushing."""
    _setup_authorized(monkeypatch)
    db_path = str(tmp_path / "aura_memory.db")
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)

    store = tn.PushedCardStore(db_path)
    orig_file = tmp_path / "战胜拖延的无痛启动法.md"
    orig_file.write_text("# 战胜拖延的无痛启动法\n\n正文内容足够长用于测试去重逻辑。\n", encoding="utf-8")
    store.mark_pushed(
        str(orig_file),
        content_hash="abc12345",
        title="战胜拖延的无痛启动法",
        source_url=tn.normalize_source_url("https://v.douyin.com/JpcBf6Skzvc/"),
    )

    gen_called = []
    classify_called = []
    monkeypatch.setattr(tb, "_generate_and_push_url_card", lambda url, cid, raw_text="": gen_called.append(url))
    monkeypatch.setattr(tb, "classify_and_save", lambda t: classify_called.append(t))

    # Send same URL embedded in Douyin share text (with tracking param)
    upd = FakeUpdate("复制打开抖音 https://v.douyin.com/JpcBf6Skzvc?utm_source=share")
    asyncio.run(tb.handle_text(upd, FakeContext()))

    assert gen_called == []
    assert classify_called == []
    assert len(upd.message.replies) == 1
    assert "这张卡出过了" in upd.message.replies[0]
    assert "战胜拖延的无痛启动法" in upd.message.replies[0]


def test_generation_failure_replies_reason_and_falls_back_to_classify_and_save(monkeypatch, tmp_path):
    """When card generation fails, bot replies with reason and falls back to classify_and_save."""
    _setup_authorized(monkeypatch)
    db_path = str(tmp_path / "aura_memory.db")
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)

    classify_calls: list[str] = []

    def fake_fail(url, cid, raw_text=""):
        raise RuntimeError("音频提取失败：视频不可访问")

    monkeypatch.setattr(tb, "_generate_and_push_url_card", fake_fail)
    monkeypatch.setattr(tb, "classify_and_save", lambda t: classify_calls.append(t) or "AI.md")

    msg = "快看这个视频 https://v.douyin.com/broken123/"
    upd = FakeUpdate(msg)
    asyncio.run(tb.handle_text(upd, FakeContext()))

    assert classify_calls == [msg]
    assert any("正在做卡片" in r for r in upd.message.replies)
    assert any("制卡失败" in r and "视频不可访问" in r and "AI.md" in r for r in upd.message.replies)


def test_plain_text_without_url_keeps_classify_and_save(monkeypatch, tmp_path):
    """Plain text with no URL continues using classify_and_save unchanged."""
    _setup_authorized(monkeypatch)
    db_path = str(tmp_path / "aura_memory.db")
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)

    gen_called = []
    classify_called = []
    monkeypatch.setattr(tb, "_generate_and_push_url_card", lambda url, cid, raw_text="": gen_called.append(url))
    monkeypatch.setattr(tb, "classify_and_save", lambda t: classify_called.append(t) or "认知提升.md")

    upd = FakeUpdate("今天悟到一个复盘原则：先记录事实，再做归因。")
    asyncio.run(tb.handle_text(upd, FakeContext()))

    assert gen_called == []
    assert classify_called == ["今天悟到一个复盘原则：先记录事实，再做归因。"]
    assert any("认知提升.md" in r for r in upd.message.replies)


def test_douyin_ytdlp_failure_generates_and_pushes_title_only_card_and_archives(monkeypatch, tmp_path):
    """When Douyin yt-dlp/media extraction fails (e.g. expired cookies), generate & push a title-only
    card from share copy marked '仅标题，未抓取视频内容' with normal buttons, and also keep classify_and_save."""
    _setup_authorized(monkeypatch)
    db_path = str(tmp_path / "aura_memory.db")
    skills_dir = tmp_path / "skills"
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_FOR_PYTEST_ONLY")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111222")

    sent_payloads: list[dict] = []

    def fake_send_msg(token, chat_id, text, reply_markup=None):
        sent_payloads.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return True

    def fake_extract_fail(url, skills_dir=None, proxy=None):
        raise RuntimeError("ERROR: [Douyin] Fresh cookies (not necessarily logged in) are needed")

    monkeypatch.setattr(tn, "_send_telegram_message", fake_send_msg)
    monkeypatch.setattr(ucs, "generate_card_for_url", fake_extract_fail)

    store = tn.PushedCardStore(db_path)
    classify_calls: list[str] = []
    monkeypatch.setattr(tb, "classify_and_save", lambda t: classify_calls.append(t) or "认知提升.md")
    monkeypatch.setattr(
        tb,
        "_generate_and_push_url_card",
        lambda url, cid, raw_text="": ucs.generate_and_push_card_for_url(
            url, store=store, chat_id=cid, skills_dir=str(skills_dir), raw_text=raw_text
        ),
    )

    douyin_msg = (
        "0.28 I@I.IV 02/24 :4pm FHv:/ 财商第一课：理财/投资/摆脱金钱焦虑指南。 "
        "# 搞钱 # 认知提升 # 女性成长 # girlstalk https://v.douyin.com/expiredCookie1/ "
        "复制此链接，打开Dou音搜索，直接观看视频！"
    )
    upd = FakeUpdate(douyin_msg)
    asyncio.run(tb.handle_text(upd, FakeContext()))

    # 1. Title-only card was generated on disk with clean title, parsed '# 标签', original URL, and NO raw error text
    md_files = list(skills_dir.glob("*.md"))
    assert len(md_files) == 1
    card_md = md_files[0].read_text(encoding="utf-8")
    assert "# 财商第一课：理财/投资/摆脱金钱焦虑指南" in card_md
    assert ":4pm" not in card_md.splitlines()[9]
    assert "仅标题，未抓取视频内容" in card_md
    assert "Fresh cookies" not in card_md
    assert "失败原因" not in card_md
    assert "#搞钱" in card_md and "#认知提升" in card_md and "#女性成长" in card_md and "#girlstalk" in card_md
    assert "https://v.douyin.com/expiredCookie1/" in card_md

    # 2. Pushed immediately via telegram_notify with marker and normal 3 buttons (no raw error text)
    assert len(sent_payloads) == 1
    pushed_text = sent_payloads[0]["text"]
    assert "财商第一课：理财/投资/摆脱金钱焦虑指南" in pushed_text
    assert "仅标题，未抓取视频内容" in pushed_text
    assert "Fresh cookies" not in pushed_text
    assert "#搞钱" in pushed_text and "#认知提升" in pushed_text
    buttons = sent_payloads[0]["reply_markup"]["inline_keyboard"][0]
    cb_data = [b["callback_data"] for b in buttons]
    assert any(c.startswith("card:read:") for c in cb_data)
    assert any(c.startswith("card:full:") for c in cb_data)
    assert any(c.startswith("card:quiz:") for c in cb_data)

    # 3. Classification archive is also preserved
    assert classify_calls == [douyin_msg]

    # 4. Subsequent duplicate send of the same URL is caught cleanly
    assert store.find_by_source_url("https://v.douyin.com/expiredCookie1/") is not None


def test_douyin_proxy_offline_queues_and_does_not_generate_title_only_card(monkeypatch, tmp_path):
    """When DOUYIN_PROXY is set and unreachable, reply 'X7d 不在线，已排队', enqueue URL, and do NOT create title-only card."""
    _setup_authorized(monkeypatch)
    db_path = str(tmp_path / "aura_memory.db")
    skills_dir = tmp_path / "skills"
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)
    monkeypatch.setenv("DOUYIN_PROXY", "socks5://100.107.134.116:1080")

    monkeypatch.setattr(ucs, "check_proxy_reachable", lambda proxy, timeout=3.0: False)
    gen_called = []
    classify_called = []
    monkeypatch.setattr(ucs, "generate_card_for_url", lambda url, skills_dir=None, proxy=None: gen_called.append(url))
    monkeypatch.setattr(tb, "classify_and_save", lambda t: classify_called.append(t))

    store = tn.PushedCardStore(db_path)
    monkeypatch.setattr(
        tb,
        "_generate_and_push_url_card",
        lambda url, cid, raw_text="": ucs.generate_and_push_card_for_url(
            url, store=store, chat_id=cid, skills_dir=str(skills_dir), raw_text=raw_text
        ),
    )

    msg = "复制打开抖音 https://v.douyin.com/offlineTest1/"
    upd = FakeUpdate(msg)
    asyncio.run(tb.handle_text(upd, FakeContext()))

    assert gen_called == []
    assert classify_called == []
    assert not skills_dir.exists() or list(skills_dir.glob("*.md")) == []
    assert any("X7d 不在线，已排队" in r for r in upd.message.replies)

    queue = ucs.DouyinRetryQueue(db_path)
    pending = queue.list_pending()
    assert len(pending) == 1
    assert pending[0]["url"] == "https://v.douyin.com/offlineTest1/"


def test_douyin_proxy_online_retries_queued_items_and_non_douyin_skips_proxy(monkeypatch, tmp_path):
    """When DOUYIN_PROXY is online, next Douyin link uses proxy and retries queued items; non-Douyin never uses proxy."""
    db_path = str(tmp_path / "aura_memory.db")
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DOUYIN_PROXY", "socks5://100.107.134.116:1080")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_FOR_PYTEST_ONLY")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111222")

    store = tn.PushedCardStore(db_path)
    queue = ucs.DouyinRetryQueue(db_path)
    queue.enqueue("https://v.douyin.com/queuedOld1/", raw_text="旧任务", chat_id="111222")

    monkeypatch.setattr(ucs, "check_proxy_reachable", lambda proxy, timeout=3.0: True)
    sent: list[str] = []
    monkeypatch.setattr(tn, "_send_telegram_message", lambda tok, cid, text, reply_markup=None: (sent.append(text) or True))

    calls: list[tuple[str, str | None]] = []

    def fake_gen(url, skills_dir=None, proxy=None):
        calls.append((url, proxy))
        idx = len(calls)
        fp = tmp_path / f"card_{idx}.md"
        fp.write_text(f"# 卡片{idx}\n\n独立正文内容用于通过相似度检查编号{idx}，确保不会冲突。\n", encoding="utf-8")
        return {
            "file_path": str(fp),
            "title": f"卡片{idx}",
            "card_data": {"title": f"卡片{idx}", "core_concepts": f"核心概念{idx}"},
            "source_url": url,
        }

    monkeypatch.setattr(ucs, "generate_card_for_url", fake_gen)

    # 1. Douyin link: uses DOUYIN_PROXY and drains queuedOld1
    res_dy = ucs.generate_and_push_card_for_url(
        "https://v.douyin.com/newOnline2/",
        store=store,
        chat_id="111222",
        skills_dir=str(skills_dir),
    )
    assert res_dy["status"] == "pushed"
    assert calls == [
        ("https://v.douyin.com/newOnline2/", "socks5://100.107.134.116:1080"),
        ("https://v.douyin.com/queuedOld1/", "socks5://100.107.134.116:1080"),
    ]
    assert queue.list_pending() == []
    assert len(sent) == 2

    # 2. Non-Douyin link: proxy MUST be None
    res_web = ucs.generate_and_push_card_for_url(
        "https://example.com/article-no-proxy",
        store=store,
        chat_id="111222",
        skills_dir=str(skills_dir),
    )
    assert res_web["status"] == "pushed"
    assert calls[-1] == ("https://example.com/article-no-proxy", None)
