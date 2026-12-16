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
    create_question_for_card,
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

    # Track file opens during indexed lookup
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
    # MUST read ONLY the single matched file (not all 10 files!)
    assert len(opened_oq_files) == 1
    assert os.path.normcase(opened_oq_files[0]) == os.path.normcase(target_path)

    # Unlinked legacy questions must NOT be returned for an unrelated card
    opened_oq_files.clear()
    assert pick_question_for_card(str(tmp_path), "卡片C", store) is None
    assert len(opened_oq_files) == 0


def test_card_quiz_timeout_uses_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    import telegram_bot as tb

    monkeypatch.setattr(tb, "CARD_QUIZ_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(tb, "habit_store", HabitStore(str(tmp_path / "habit.db")))

    def slow_resolver(card_id, card_title, cancel_event=None):
        time.sleep(0.6)
        return {"filename": "never.md", "prompt": "never"}

    monkeypatch.setattr(tb, "_resolve_or_create_card_quiz", slow_resolver)

    replies = []

    class FakeChat:
        id = 123456

    class FakeMessage:
        text = "🆕 新卡片 · 认知\n《反脆弱系统》\n💡 摘要"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeQuery:
        data = "card:quiz:abc123"
        message = FakeMessage()

        async def answer(self, text="", show_alert=False):
            pass

    class FakeUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()

    class FakeContext:
        bot_data = {}
        user_data = {}

    async def run_and_measure():
        t0 = time.monotonic()
        await tb.card_callback_handler(FakeUpdate(), FakeContext())
        return time.monotonic() - t0

    elapsed = asyncio.run(run_and_measure())
    assert elapsed < 0.5
    assert len(replies) == 1
    assert "反脆弱系统" in replies[0]


def test_card_quiz_generates_new_question_when_none_linked(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)

    # Only legacy unlinked question exists
    _write_oq(str(oq_dir), "旧题_0.md", linked_card=None)
    # Create target skill card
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

    assert len(replies) == 1
    assert "贝叶斯更新" in replies[0]
    assert "<tg-spoiler>提示：" in replies[0]
    # Answering state is automatically set so voice/text reply archives immediately
    assert "answering_oq" in ctx.user_data
    generated_pick = ctx.user_data["answering_oq"]
    assert os.path.isfile(generated_pick["filepath"])

    # Verify voice/text answer archives and updates oq_index status to 已回答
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
    monkeypatch.setattr(tb, "CARD_QUIZ_TIMEOUT_SECONDS", 2.0)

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
        await asyncio.sleep(0.05)  # Ensure first call holds the single-flight lock
        t2 = asyncio.create_task(tb.card_callback_handler(FakeUpdate(), ctx))
        await asyncio.gather(t1, t2)

    asyncio.run(fire_twice())

    # Only 1 question generated and 1 file created; duplicate click got "正在出题"
    assert len(gen_calls) == 1
    assert len(list(oq_dir.glob("*.md"))) == 1
    assert len(replies) == 1
    assert any("正在出题" in a for a in answers)


def test_card_quiz_timeout_aborts_file_write_no_orphan(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)
    (skills_dir / "长尾效应.md").write_text("# 长尾效应\n## 核心概念\n尾部需求聚合。", encoding="utf-8")

    import telegram_bot as tb

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    monkeypatch.setattr(tb, "CARD_QUIZ_TIMEOUT_SECONDS", 0.12)

    finished = []

    def slow_gen(title, body):
        time.sleep(0.35)
        finished.append(True)
        return "这题超时后不应该落盘"

    monkeypatch.setattr(tb, "_gemini_generate_card_question", slow_gen)

    replies = []

    class FakeChat:
        id = 123456

    class FakeMessage:
        text = "🆕 新卡片 · 商业\n《长尾效应》\n💡 尾部需求聚合。"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeQuery:
        data = "card:quiz:orphan123"
        message = FakeMessage()

        async def answer(self, text="", show_alert=False):
            pass

    class FakeUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()

    class FakeContext:
        bot_data = {}
        user_data = {}

    asyncio.run(tb.card_callback_handler(FakeUpdate(), FakeContext()))

    # Worker thread finished after timeout, yet MUST NOT have written any orphan file or index row
    assert finished == [True]
    assert len(list(oq_dir.glob("*.md"))) == 0
    assert len(store.get_oq_index_map()) == 0
    assert len(replies) == 1
    assert "长尾效应" in replies[0]
