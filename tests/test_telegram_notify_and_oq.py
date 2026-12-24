import os
import sys

import pytest

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
for p in (SRC_DIR, BOT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import daily_digest
import telegram_notify as tn
from habit_store import HabitStore
from open_questions import (
    format_open_question_html,
    pick_random_unanswered_question,
    skip_question,
)


def test_new_card_push_dedup_and_no_repush_on_edit(monkeypatch, tmp_path):
    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")

    sent_msgs = []
    sent_docs = []
    monkeypatch.setattr(
        tn, "_send_telegram_message", lambda token, cid, text, reply_markup=None: sent_msgs.append((text, reply_markup)) or True
    )
    monkeypatch.setattr(
        tn, "_send_telegram_document", lambda token, cid, path, caption="": sent_docs.append(path) or True
    )

    store = tn.PushedCardStore(str(tmp_path / "pushed.db"))
    card_path = tmp_path / "控制二分法.md"
    card_path.write_text("# 控制二分法\n## 核心概念\n区分可控与不可控。", encoding="utf-8")

    card_data = {
        "title": "控制二分法",
        "category": "认知提升",
        "core_concepts": "区分可控与不可控，把精力集中在可控动作上。",
        "action_sop": "1. 列出焦虑点\n2. 划掉不可控项\n3. 立刻做最小可控动作",
    }

    # First push sends ONLY 1 summary message (no automatic .md attachment until user clicks '看全文')
    assert tn.notify_new_card(str(card_path), card_data=card_data, store=store) is True
    assert len(sent_msgs) == 1
    assert len(sent_docs) == 0
    text, markup = sent_msgs[0]
    assert "🆕 新卡片 · 认知提升" in text
    assert "《控制二分法》" in text
    # Verify callback_data stays well under Telegram's 64-byte limit
    for btn in markup["inline_keyboard"][0]:
        assert len(btn["callback_data"].encode("utf-8")) <= 64

    # Modify card (e.g. SM-2 review date update) -> MUST NOT re-push
    card_path.write_text("---\nsm2_next_review: 2026-12-20\n---\n# 控制二分法\n", encoding="utf-8")
    assert tn.notify_new_card(str(card_path), card_data=card_data, store=store) is False
    assert len(sent_msgs) == 1


def test_first_deploy_seeds_existing_cards_and_poll_pushes_only_new(monkeypatch, tmp_path):
    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")

    sent_msgs = []
    monkeypatch.setattr(tn, "_send_telegram_message", lambda *a, **kw: sent_msgs.append(a[2]) or True)
    monkeypatch.setattr(tn, "_send_telegram_document", lambda *a, **kw: True)

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "历史卡片1.md").write_text("# 历史卡片1", encoding="utf-8")
    (skills_dir / "历史卡片2.md").write_text("# 历史卡片2", encoding="utf-8")

    store = tn.PushedCardStore(str(tmp_path / "pushed.db"))

    # First deploy: seeds 2 historical cards, sends 0 messages
    stats1 = tn.poll_new_cards(str(skills_dir), store=store)
    assert stats1["seeded"] == 2
    assert stats1["single"] == 0
    assert len(sent_msgs) == 0

    # Manual new card dropped later -> poll fallback pushes it once
    (skills_dir / "新卡片3.md").write_text("# 新卡片3", encoding="utf-8")
    stats2 = tn.poll_new_cards(str(skills_dir), store=store)
    assert stats2["single"] == 1
    assert len(sent_msgs) == 1

    # Next poll -> nothing new
    stats3 = tn.poll_new_cards(str(skills_dir), store=store)
    assert stats3["single"] == 0
    assert len(sent_msgs) == 1


def test_batch_backlog_5_cards_rate_limited_to_3_single_plus_1_merged(monkeypatch, tmp_path):
    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")

    sent_msgs = []
    monkeypatch.setattr(tn, "_send_telegram_message", lambda *a, **kw: sent_msgs.append(a[2]) or True)
    monkeypatch.setattr(tn, "_send_telegram_document", lambda *a, **kw: True)

    store = tn.PushedCardStore(str(tmp_path / "pushed.db"))
    batch = []
    for i in range(5):
        p = tmp_path / f"卡_{i}.md"
        p.write_text(f"# 卡_{i}", encoding="utf-8")
        batch.append((str(p), {"title": f"卡_{i}", "category": "AI", "core_concepts": "概念"}))

    res = tn.notify_cards_batch(batch, source="inbox", store=store)
    assert res["single"] == 3
    assert res["merged"] == 2
    assert len(sent_msgs) == 4  # 3 single + 1 merged


def test_push_failure_never_raises_and_auto_source_respects_flag(monkeypatch, tmp_path):
    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")
    monkeypatch.setenv("PUSH_NEW_CARD_AUTO", "false")

    store = tn.PushedCardStore(str(tmp_path / "pushed.db"))
    p1 = tmp_path / "auto_card.md"
    p1.write_text("# 自动卡", encoding="utf-8")
    assert tn.notify_new_card(str(p1), source="auto", store=store) is False

    # Network crash inside send -> returns False, does not raise
    def boom(*a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(tn, "_send_telegram_message", boom)
    p2 = tmp_path / "inbox_card.md"
    p2.write_text("# 收件箱卡", encoding="utf-8")
    assert tn.notify_new_card(str(p2), source="inbox", store=store) is False


def test_open_questions_context_read_gate_spoiler_and_skip(monkeypatch, tmp_path):
    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)
    monkeypatch.setattr(daily_digest, "OPEN_QUESTIONS_DIR", str(oq_dir))

    cards = [
        {
            "filename": "复利效应.md",
            "content": "# 复利效应\n## 核心概念\n微小持续改进在长期产生指数级回报。",
        }
    ]
    digest_text = "## 🤔 开放性思考\n1. **复利边界**：在轮班制下如何维持每天 5 分钟不中断？"
    daily_digest.extract_and_save_open_questions(digest_text, cards=cards)

    created = list(oq_dir.glob("*.md"))
    assert len(created) == 1
    body = created[0].read_text(encoding="utf-8")
    assert "关联卡片: [[复利效应]]" in body
    assert "## 📎 来源卡片摘录" in body
    assert "微小持续改进" in body

    # Unread card -> NOT picked when read_card_titles is empty
    store = HabitStore(str(tmp_path / "habit.db"))
    assert pick_random_unanswered_question(str(tmp_path), read_card_titles=store.get_read_card_titles()) is None

    # Mark card as read -> picked with source card & spoiler hint
    store.mark_card_read("复利效应")
    pick = pick_random_unanswered_question(str(tmp_path), read_card_titles=store.get_read_card_titles())
    assert pick is not None
    assert "复利效应" in pick["source_cards"]
    html_msg = format_open_question_html(pick)
    assert "📎 来自：《复利效应》" in html_msg
    assert "<tg-spoiler>提示：" in html_msg

    # Skip question -> state becomes 已跳过 -> never picked again
    assert skip_question(pick) is True
    assert pick_random_unanswered_question(str(tmp_path), read_card_titles=store.get_read_card_titles()) is None


def test_env_path_normalization_strips_quotes(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    import telegram_bot as tb

    assert tb._normalize_env_path('"/mnt/gdrive/Obsidian/Knowledge Base"') == "/mnt/gdrive/Obsidian/Knowledge Base"
    assert tb._normalize_env_path("'/mnt/gdrive/Obsidian/Knowledge Base'") == "/mnt/gdrive/Obsidian/Knowledge Base"
    assert tb._normalize_env_path("/mnt/gdrive/Obsidian / Knowledge Base ") == "/mnt/gdrive/Obsidian/Knowledge Base"


def test_missing_file_is_not_pushed_or_recorded(monkeypatch, tmp_path):
    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")

    sent = []
    monkeypatch.setattr(tn, "_send_telegram_message", lambda *a, **kw: sent.append(a) or True)

    store = tn.PushedCardStore(str(tmp_path / "pushed.db"))
    missing_path = str(tmp_path / "不存在的卡片.md")

    assert tn.notify_new_card(missing_path, store=store) is False
    assert len(sent) == 0
    assert store.count() == 0


def test_card_full_callback_uses_recorded_path_first(monkeypatch, tmp_path):
    import asyncio

    tn.reset_rate_limiter()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("PUSH_NEW_CARD", "true")

    # Card lives in a nested subdir with a filename different from the display title
    nested_dir = tmp_path / "05 技能库" / "交易心理"
    nested_dir.mkdir(parents=True)
    real_file = nested_dir / "custom_filename_trigger.md"
    real_file.write_text("# 交易冷静期触发器\n正文内容", encoding="utf-8")

    db_path = str(tmp_path / "pushed.db")
    store = tn.PushedCardStore(db_path)
    monkeypatch.setattr(tn, "_send_telegram_message", lambda *a, **kw: True)
    assert tn.notify_new_card(
        str(real_file),
        card_data={"title": "交易冷静期触发器", "category": "财商", "core_concepts": "冷静 10 分钟"},
        store=store,
    ) is True

    cid = tn.compute_card_id(str(real_file))
    assert store.lookup_path_by_card_id(cid) == os.path.abspath(str(real_file))

    # Point telegram_bot to this DB and verify card:full:<cid> serves the recorded real_file
    monkeypatch.setenv("PUSHED_CARDS_DB_PATH", db_path)
    import telegram_bot as tb

    sent_docs = []

    class FakeMessage:
        text = "🆕 新卡片 · 财商\n《交易冷静期触发器》\n💡 冷静 10 分钟"

        async def reply_document(self, document, filename):
            sent_docs.append((filename, document.read().decode("utf-8")))

        async def reply_text(self, text, **kwargs):
            raise AssertionError(f"Unexpected fallback reply_text: {text}")

    class FakeQuery:
        data = f"card:full:{cid}"
        message = FakeMessage()

        async def answer(self, text=""):
            pass

    class FakeChat:
        id = 123456

    class FakeUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()

    class FakeContext:
        bot_data = {}
        user_data = {}

    asyncio.run(tb.card_callback_handler(FakeUpdate(), FakeContext()))
    assert len(sent_docs) == 1
    assert sent_docs[0][0] == "custom_filename_trigger.md"
    assert "正文内容" in sent_docs[0][1]


def test_build_card_push_message_formats_structured_dicts_and_stringified_dicts(tmp_path):
    card_path = tmp_path / "深度工作触发器.md"
    card_path.write_text("# 深度工作触发器\n正文", encoding="utf-8")

    # 1. Native Python list[dict] + dict (Feynman-Juicer output shape)
    native_data = {
        "title": "深度工作触发器",
        "category": "效率",
        "core_concepts": [
            {
                "timestamp": "[01:23]",
                "concept": "注意力残留",
                "explanation": "频繁切换任务会导致认知带宽持续损耗。",
            },
            {
                "timestamp": "[04:56]",
                "concept": "微启动",
                "explanation": "用小于5秒的物理动作绕过大脑阻力。",
            },
        ],
        "action_sop": {
            "if_trigger": "坐在电脑前发呆超过5分钟",
            "then_checklist": [
                "第1步：手机扔到客厅",
                "第2步：打开编辑器写一行注释",
                "第3步：计时25分钟做完即停",
            ],
            "else_fallback": "合上电脑散步10分钟",
        },
    }
    text1, markup1 = tn.build_card_push_message(str(card_path), card_data=native_data)
    assert "{'" not in text1
    assert "timestamp" not in text1.lower()
    assert "注意力残留：频繁切换任务会导致认知带宽持续损耗。" in text1
    assert "微启动：用小于5秒的物理动作绕过大脑阻力。" in text1
    assert "IF：坐在电脑前发呆超过5分钟" in text1
    assert "第1步：手机扔到客厅" in text1
    assert len(text1) <= 800
    assert len(markup1["inline_keyboard"][0]) == 3

    # 2. Stringified Python dict/list (parsed via ast.literal_eval)
    stringified_data = {
        "title": "深度工作触发器",
        "category": "效率",
        "core_concepts": repr(native_data["core_concepts"]),
        "action_sop": repr(native_data["action_sop"]),
    }
    text2, _ = tn.build_card_push_message(str(card_path), card_data=stringified_data)
    assert "{'" not in text2
    assert "timestamp" not in text2.lower()
    assert "注意力残留：频繁切换任务会导致认知带宽持续损耗。" in text2
    assert "IF：坐在电脑前发呆超过5分钟" in text2
    assert len(text2) <= 800

    # 3. Malformed/truncated stringified dict (ast.literal_eval fails -> sanitized plain text, <= 800 chars)
    malformed_data = {
        "title": "异常格式卡片",
        "category": "测试",
        "core_concepts": "[{'timestamp': '[00:12]', 'concept': '残缺概念', 'explanation': '" + ("很长的解释" * 200),
        "action_sop": "{'if_trigger': '触发条件', 'then_checklist': ['动作一'" + ("补充说明" * 200),
    }
    text3, _ = tn.build_card_push_message(str(card_path), card_data=malformed_data)
    assert "{'" not in text3
    assert "timestamp" not in text3.lower()
    assert len(text3) <= 800
