import asyncio
import builtins
import os
import sys
import time

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import HabitStore
from open_questions import (
    pick_question_for_card,
    save_answer,
    sync_oq_index,
)


def _write_oq(oq_dir, filename, status="持续迭代", linked_card=None, prompt="测试问题？"):
    rel = f"关联卡片: [[{linked_card}]]\n" if linked_card else ""
    content = (
        f"---\n状态: {status}\n{rel}---\n"
        f"# {filename}\n\n"
        f"## ❓ 命题重述\n> **当前思考的问题是：**\n> {prompt}\n\n"
        f"## 📎 来源卡片摘录\n- **《{linked_card or '旧题'}》**：核心摘录\n\n"
        f"## 🎯 核心破局点\n> **一句话回答：** \n"
    )
    path = os.path.join(oq_dir, filename)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def test_oq_index_hits_single_file_without_full_scan(monkeypatch, tmp_path):
    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    oq_dir.mkdir(parents=True)

    # 8 legacy unlinked questions + 2 linked questions
    for i in range(8):
        _write_oq(str(oq_dir), f"旧题_{i}.md", linked_card=None, prompt=f"旧问题 {i}")
    target_path = _write_oq(str(oq_dir), "思考_卡片A.md", linked_card="卡片A", prompt="卡片A怎么用？")
    _write_oq(str(oq_dir), "思考_卡片B.md", linked_card="卡片B", prompt="卡片B怎么用？")

    store = HabitStore(str(tmp_path / "habit.db"))
    stats1 = sync_oq_index(str(tmp_path), store)
    assert stats1["total"] == 10
    assert stats1["updated"] == 10

    real_open = builtins.open
    opened_oq_files = []

    def counting_open(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and os.path.normcase(os.path.normpath(str(oq_dir))) in os.path.normcase(os.path.normpath(str(file))):
            opened_oq_files.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)

    pick = pick_question_for_card(str(tmp_path), "卡片A", store)
    assert pick is not None
    assert pick["filename"] == "思考_卡片A.md"
    assert pick["prompt"] == "卡片A怎么用？"
    assert len(opened_oq_files) == 1
    assert os.path.normcase(opened_oq_files[0]) == os.path.normcase(target_path)

    # Unlinked legacy questions must NOT be returned for an unrelated card
    opened_oq_files.clear()
    assert pick_question_for_card(str(tmp_path), "卡片C", store) is None
    assert len(opened_oq_files) == 0


def test_card_quiz_generates_new_question_with_placeholder(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)

    _write_oq(str(oq_dir), "旧题_0.md", linked_card=None)
    (skills_dir / "贝叶斯更新.md").write_text(
        "# 贝叶斯更新\n## 核心概念\n用新证据持续修正先验概率。\n", encoding="utf-8"
    )

    import telegram_bot as tb

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    monkeypatch.setattr(
        tb,
        "_gemini_generate_card_question",
        lambda title, body: f"最近哪件事你应该用《{title}》修正原本的判断？",
    )

    replies = []

    class FakeChat:
        id = 123456

    class FakeMessage:
        text = "🆕 新卡片 · 思维\n《贝叶斯更新》\n💡 用新证据持续修正先验概率。"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeQuery:
        data = "card:quiz:deadbeef1234"
        message = FakeMessage()

        async def answer(self, text="", show_alert=False):
            pass

    class FakeUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()

    class FakeContext:
        bot_data = {}
        user_data = {}

    ctx = FakeContext()
    asyncio.run(tb.card_callback_handler(FakeUpdate(), ctx))

    # Placeholder sent first, then generated question
    assert len(replies) == 2
    assert "正在按卡片内容出题" in replies[0]
    assert "贝叶斯更新" in replies[1]
    assert "<tg-spoiler>提示：" in replies[1]
    assert "answering_oq" in ctx.user_data
    generated_pick = ctx.user_data["answering_oq"]
    assert os.path.isfile(generated_pick["filepath"])

    assert save_answer(generated_pick, "我今天修正了对轮班作息的判断。", store=store) is True
    assert store.get_oq_index_map()[generated_pick["filename"]]["status"] == "已回答"


def test_card_quiz_single_flight_rejects_duplicate_clicks(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)
    (skills_dir / "单一职责.md").write_text("# 单一职责\n## 核心概念\n一次只做一件事。", encoding="utf-8")

    import telegram_bot as tb

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    monkeypatch.setattr(tb, "CARD_QUIZ_GENERATE_TIMEOUT_SECONDS", 2.0)

    gen_calls = []

    def slow_gen(title, body):
        gen_calls.append(title)
        time.sleep(0.25)
        return f"围绕《{title}》怎么拆分任务？"

    monkeypatch.setattr(tb, "_gemini_generate_card_question", slow_gen)

    replies = []
    answers = []

    class FakeChat:
        id = 123456

    class FakeMessage:
        text = "🆕 新卡片 · 工程\n《单一职责》\n💡 一次只做一件事。"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeQuery:
        data = "card:quiz:sf1234"
        message = FakeMessage()

        async def answer(self, text="", show_alert=False):
            answers.append(text)

    class FakeUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()

    class FakeContext:
        bot_data = {}
        user_data = {}

    async def fire_twice():
        ctx = FakeContext()
        t1 = asyncio.create_task(tb.card_callback_handler(FakeUpdate(), ctx))
        await asyncio.sleep(0.05)
        t2 = asyncio.create_task(tb.card_callback_handler(FakeUpdate(), ctx))
        await asyncio.gather(t1, t2)

    asyncio.run(fire_twice())

    assert len(gen_calls) == 1
    assert len(list(oq_dir.glob("*.md"))) == 1
    assert any("正在出题" in a for a in answers)


def test_fallback_quiz_persists_no_orphan_and_reply_archives_not_classified(monkeypatch, tmp_path):
    """When generation times out:
    1. Slow thread is cancelled and writes NO orphan file.
    2. Fallback question IS persisted as a real question file (with 关联卡片 + 来源卡片摘录) and sets answering_oq.
    3. User's subsequent text reply archives into that question file and does NOT invoke classify_and_save.
    """
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)
    (skills_dir / "长尾效应.md").write_text("# 长尾效应\n## 核心概念\n尾部需求聚合带来长期复利。", encoding="utf-8")

    import telegram_bot as tb

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    monkeypatch.setattr(tb, "CARD_QUIZ_INDEX_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(tb, "CARD_QUIZ_GENERATE_TIMEOUT_SECONDS", 0.12)

    slow_done = []

    def slow_gen(title, body):
        time.sleep(0.35)
        slow_done.append(True)
        return "这题超时后不应该落盘"

    monkeypatch.setattr(tb, "_gemini_generate_card_question", slow_gen)

    classify_called = []
    monkeypatch.setattr(tb, "classify_and_save", lambda text: classify_called.append(text))

    replies = []

    class FakeChat:
        id = 123456

    class FakeCardMessage:
        text = "🆕 新卡片 · 商业\n《长尾效应》\n💡 尾部需求聚合带来长期复利。"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeQuery:
        data = "card:quiz:orphan123"
        message = FakeCardMessage()

        async def answer(self, text="", show_alert=False):
            pass

    class FakeCallbackUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()
        effective_message = None

    class FakeContext:
        bot_data = {}
        user_data = {}

    ctx = FakeContext()
    asyncio.run(tb.card_callback_handler(FakeCallbackUpdate(), ctx))

    # Wait for slow generator thread to finish and confirm it wrote NO second/orphan file
    assert slow_done == [True]
    files = list(oq_dir.glob("*.md"))
    assert len(files) == 1
    file_text = files[0].read_text(encoding="utf-8")
    assert "关联卡片: [[长尾效应]]" in file_text
    assert "## 📎 来源卡片摘录" in file_text
    assert "这题超时后不应该落盘" not in file_text
    assert "answering_oq" in ctx.user_data

    # User now replies with normal text -> MUST archive to the fallback question file, NOT classify_and_save
    text_replies = []

    class FakeUserMessage:
        text = "我会把长尾效应应用在细分自动化工具的积累上。"

        async def reply_text(self, text, **kwargs):
            text_replies.append(text)

    class FakeTextUpdate:
        effective_chat = FakeChat()
        message = FakeUserMessage()
        effective_message = message
        callback_query = None

    asyncio.run(tb.handle_text(FakeTextUpdate(), ctx))

    assert classify_called == []
    assert "answering_oq" not in ctx.user_data
    updated_text = files[0].read_text(encoding="utf-8")
    assert "状态: 已回答" in updated_text
    assert "我会把长尾效应应用在细分自动化工具的积累上。" in updated_text
    assert store.get_oq_index_map()[files[0].name]["status"] == "已回答"
