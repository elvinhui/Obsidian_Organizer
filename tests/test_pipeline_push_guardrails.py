import asyncio
import datetime
import os
import sys

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
for p in (SRC_DIR, BOT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import config as cfg
import spaced_review as sr
import telegram_notify as tn
from habit_store import HabitStore


def test_quiet_hours_defers_new_cards_and_flushes_merged_after_7am(monkeypatch, tmp_path):
    """During 23:00-07:00 Asia/Singapore, new cards are NOT pushed; after 07:00 they flush as 1 merged message."""
    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")

    sent_msgs = []
    monkeypatch.setattr(
        tn, "_send_telegram_message", lambda token, cid, text, reply_markup=None: sent_msgs.append(text) or True
    )

    skills_dir = tmp_path / "05 技能库"
    skills_dir.mkdir()
    c1 = skills_dir / "夜间卡A.md"
    c2 = skills_dir / "夜间卡B.md"
    c1.write_text("# 夜间卡A\n## 核心概念\n第一张卡片的独特内容，用于测试静默时段延迟合并推送机制。", encoding="utf-8")
    c2.write_text("# 夜间卡B\n## 核心概念\n第二张完全不同主题的卡片，验证清晨七点后只发一条汇总消息。", encoding="utf-8")

    store = tn.PushedCardStore(str(tmp_path / "pushed.db"))

    # 00:58 SGT -> quiet hours -> MUST NOT send
    t_night = datetime.datetime(2026, 12, 17, 0, 58, tzinfo=tn.SG_TZ)
    assert tn.is_quiet_hours(t_night) is True
    assert tn.notify_new_card(str(c1), source="inbox", store=store, now=t_night) is False
    assert tn.notify_new_card(str(c2), source="inbox", store=store, now=t_night) is False
    assert sent_msgs == []
    assert len(store.get_deferred_cards()) == 2

    # 23:15 SGT -> also quiet hours
    assert tn.is_quiet_hours(datetime.datetime(2026, 12, 17, 23, 15, tzinfo=tn.SG_TZ)) is True

    # 07:05 SGT -> daytime -> poll_new_cards flushes both deferred cards in 1 single merged message
    t_morning = datetime.datetime(2026, 12, 17, 7, 5, tzinfo=tn.SG_TZ)
    assert tn.is_quiet_hours(t_morning) is False
    stats = tn.poll_new_cards(str(skills_dir), store=store, now=t_morning)
    assert stats["merged"] == 2
    assert stats["single"] == 0
    assert len(sent_msgs) == 1
    assert "夜间卡A" in sent_msgs[0]
    assert "夜间卡B" in sent_msgs[0]
    assert store.get_deferred_cards() == []


def test_spaced_review_no_standalone_telegram_push_and_weekly_summary_includes_count(monkeypatch, tmp_path):
    """save_review_checklist must generate markdown without sending standalone Telegram;
    Sunday weekly_summary_job includes '本周复习 x 张待完成'."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    review_dir = tmp_path / "03 资产库_Areas" / "每日复习"
    monkeypatch.setattr(sr, "REVIEW_DIR", str(review_dir))

    http_posts = []
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **kw: http_posts.append((a, kw)))

    today = datetime.date(2026, 12, 17)
    out = sr.save_review_checklist(
        today,
        [{"title": "反拖延触发器", "interval": 1, "ease": 2.5, "filepath": str(tmp_path / "a.md")}],
    )
    assert os.path.isfile(out)
    # No standalone Telegram push from save_review_checklist
    assert http_posts == []

    # Add another checklist day in the same ISO week (1 checked, 1 unchecked -> total 2 pending this week)
    other = review_dir / "间隔复习_2026-12-16.md"
    other.write_text("- [x] [[已完成卡]]\n- [ ] [[待完成卡2]]\n", encoding="utf-8")

    import telegram_bot as tb

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    monkeypatch.setattr(tb, "sync_weekly_habit_report", lambda d: ("习惯周报.md", True))
    monkeypatch.setattr(
        tb,
        "sync_weekly_screentime_report",
        lambda d: ("屏幕时间.md", True, {"has_data": False}),
    )
    monkeypatch.setattr(tb, "now_sg", lambda: datetime.datetime(2026, 12, 20, 16, 0, tzinfo=tn.SG_TZ))

    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append(text)

    class FakeContext:
        bot = FakeBot()
        bot_data = {}

    asyncio.run(tb.weekly_summary_job(FakeContext()))
    assert len(sent) == 1
    assert "本周复习：2 张待完成" in sent[0]


def test_cap_exceeding_env_is_clamped_and_startup_summary_logs_config(monkeypatch):
    """MAX_DAILY_REVIEWS=7 in env is clamped to 1; startup config summary includes all required fields."""
    monkeypatch.setenv("MAX_DAILY_REVIEWS", "7")
    monkeypatch.setenv("PUSH_NEW_CARD_AUTO", "false")
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "obsidiancrawler")

    assert sr.get_max_daily_reviews() == 1
    assert cfg.get_pipeline_config()["max_daily_reviews"] == 1

    summary = cfg.format_startup_config_summary(resolve_bot_username=False)
    assert "@obsidiancrawler" in summary
    assert "MAX_DAILY_REVIEWS=1 (env=7 clamped)" in summary
    assert "PUSH_NEW_CARD_AUTO=False" in summary
    assert "commit=" in summary


def test_same_source_url_or_similar_body_second_card_not_pushed_within_24h(monkeypatch, tmp_path):
    """Cards with different titles/paths sharing the same source_url OR highly similar body
    must only push once within 24h."""
    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")

    sent_msgs = []
    monkeypatch.setattr(
        tn, "_send_telegram_message", lambda token, cid, text, reply_markup=None: sent_msgs.append(text) or True
    )

    store = tn.PushedCardStore(str(tmp_path / "pushed.db"))
    t_day = datetime.datetime(2026, 12, 17, 9, 18, tzinfo=tn.SG_TZ)

    # Case 1: Same source_url (with tracking param variation), different titles & paths
    card_a = tmp_path / "标题版本A.md"
    card_b = tmp_path / "标题版本B.md"
    card_a.write_text("# 标题版本A\n来源链接: https://example.com/post/42?utm_source=tg\n第一版摘要内容完全不同。", encoding="utf-8")
    card_b.write_text("# 标题版本B\n来源链接: https://example.com/post/42/\n第二版完全改写后的摘要内容。", encoding="utf-8")

    assert tn.notify_new_card(str(card_a), store=store, now=t_day) is True
    assert tn.notify_new_card(str(card_b), store=store, now=t_day + datetime.timedelta(minutes=5)) is False
    assert len(sent_msgs) == 1

    # Case 2: No source_url, different titles & paths, but highly similar normalized body within 24h
    body_core = (
        "## 💡 核心概念\n在复杂系统中，与其预测黑天鹅事件，不如构建杠铃策略："
        "将百分之九十资源放在极度安全的底仓，百分之十投入高凸性非对称机会，从而在波动中获益。"
    )
    card_c = tmp_path / "杠铃策略解析.md"
    card_d = tmp_path / "反脆弱资产配置法.md"
    card_c.write_text(f"---\n创建时间: 2026-12-17 09:18\n---\n# 杠铃策略解析\n{body_core}\n", encoding="utf-8")
    card_d.write_text(f"---\n创建时间: 2026-12-17 09:19\n---\n# 反脆弱资产配置法\n{body_core}补充一句。\n", encoding="utf-8")

    assert tn.notify_new_card(str(card_c), store=store, now=t_day) is True
    assert tn.notify_new_card(str(card_d), store=store, now=t_day + datetime.timedelta(minutes=1)) is False
    assert len(sent_msgs) == 2


def test_template_engine_does_not_duplicate_notify_hook(monkeypatch, tmp_path):
    """template_engine.render_and_save must NOT trigger notify_new_card_async (single hook lives in main.py)."""
    import template_engine as te

    skills_dir = tmp_path / "05 技能库"
    skills_dir.mkdir()
    monkeypatch.setattr(te, "SKILLS_DIR", str(skills_dir))

    notify_calls = []
    monkeypatch.setattr(tn, "notify_new_card_async", lambda *a, **kw: notify_calls.append(a))

    saved = te.render_and_save(
        {
            "title": "单一通知钩子验证",
            "category": "思维模型",
            "tags": ["测试"],
            "core_concepts": "核心概念",
            "action_sop": "行动步骤",
            "connections": "关联",
        }
    )
    assert os.path.isfile(saved)
    assert notify_calls == []
