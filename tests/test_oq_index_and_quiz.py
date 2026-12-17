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


def test_card_quiz_generation_between_index_and_generate_timeout_persists_real_question(monkeypatch, tmp_path):
    """Generation taking longer than index timeout (5s) but within generate timeout (20s)
    must NOT be cancelled by cancel_event, and must persist the real generated question."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)
    (skills_dir / "复利曲线.md").write_text("# 复利曲线\n## 核心概念\n前期平缓后期指数爆发。", encoding="utf-8")

    import telegram_bot as tb

    # Verify production timeout constants match 5s index / 20s generate
    assert tb.CARD_QUIZ_INDEX_TIMEOUT_SECONDS == 5.0
    assert tb.CARD_QUIZ_GENERATE_TIMEOUT_SECONDS == 20.0

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    # Scaled 5s/20s window: index=0.08s, generate=0.60s, actual generation=0.22s (in 5-20s band)
    monkeypatch.setattr(tb, "CARD_QUIZ_INDEX_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(tb, "CARD_QUIZ_GENERATE_TIMEOUT_SECONDS", 0.60)

    def medium_gen(title, body):
        time.sleep(0.22)
        return f"【真题】你目前哪项习惯正处在《{title}》的前期平缓期？"

    monkeypatch.setattr(tb, "_gemini_generate_card_question", medium_gen)

    replies = []

    class FakeChat:
        id = 123456

    class FakeMessage:
        text = "🆕 新卡片 · 成长\n《复利曲线》\n💡 前期平缓后期指数爆发。"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeQuery:
        data = "card:quiz:band520"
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

    assert len(replies) == 2
    assert "正在按卡片内容出题" in replies[0]
    assert "【真题】你目前哪项习惯正处在《复利曲线》的前期平缓期？" in replies[1]

    files = list(oq_dir.glob("*.md"))
    assert len(files) == 1
    file_text = files[0].read_text(encoding="utf-8")
    assert "【真题】你目前哪项习惯正处在《复利曲线》的前期平缓期？" in file_text
    assert store.get_answering_oq(123456) is not None
    assert store.get_answering_oq(123456)["filename"] == files[0].name


def test_answering_oq_survives_bot_restart_and_archives_answer(monkeypatch, tmp_path):
    """answering_oq is persisted in habit.db; after a simulated bot restart (empty user_data +
    fresh HabitStore), user's reply still archives to the question file and is NOT classified."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)
    (skills_dir / "控制二分法.md").write_text("# 控制二分法\n## 核心概念\n只关注可控变量。", encoding="utf-8")

    import telegram_bot as tb

    db_path = str(tmp_path / "habit.db")
    store_before = HabitStore(db_path)
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store_before)
    monkeypatch.setattr(
        tb,
        "_gemini_generate_card_question",
        lambda title, body: f"今天哪件烦心事可以用《{title}》拆成可控与不可控？",
    )

    class FakeChat:
        id = 123456

    class FakeCardMessage:
        text = "🆕 新卡片 · 思维\n《控制二分法》\n💡 只关注可控变量。"

        async def reply_text(self, text, **kwargs):
            pass

    class FakeQuery:
        data = "card:quiz:restart1"
        message = FakeCardMessage()

        async def answer(self, text="", show_alert=False):
            pass

    class FakeCallbackUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()

    class FakeContext:
        def __init__(self):
            self.bot_data = {}
            self.user_data = {}

    asyncio.run(tb.card_callback_handler(FakeCallbackUpdate(), FakeContext()))

    files = list(oq_dir.glob("*.md"))
    assert len(files) == 1

    # Simulate full bot restart: brand-new HabitStore + empty Context (user_data/bot_data wiped)
    store_after = HabitStore(db_path)
    monkeypatch.setattr(tb, "habit_store", store_after)
    classify_called = []
    monkeypatch.setattr(tb, "classify_and_save", lambda text: classify_called.append(text))

    text_replies = []

    class FakeUserMessage:
        text = "把注意力收回到今天能完成的 5 分钟主线上。"

        async def reply_text(self, text, **kwargs):
            text_replies.append(text)

    class FakeTextUpdate:
        effective_chat = FakeChat()
        message = FakeUserMessage()
        effective_message = message
        callback_query = None

    restarted_ctx = FakeContext()
    assert restarted_ctx.user_data == {}

    asyncio.run(tb.handle_text(FakeTextUpdate(), restarted_ctx))

    assert classify_called == []
    assert any("回答已记录" in r for r in text_replies)
    updated_text = files[0].read_text(encoding="utf-8")
    assert "状态: 已回答" in updated_text
    assert "把注意力收回到今天能完成的 5 分钟主线上。" in updated_text
    assert store_after.get_answering_oq(123456) is None
    assert store_after.get_oq_index_map()[files[0].name]["status"] == "已回答"


def test_answering_oq_expired_after_2h_does_not_archive_normal_message(monkeypatch, tmp_path):
    """After 2 hours, answering_oq expires: normal text messages must NOT be archived into
    the old question file and must fall through to classify_and_save."""
    import datetime

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    oq_dir.mkdir(parents=True)
    q_path = _write_oq(str(oq_dir), "思考_过期测试.md", linked_card="过期测试", prompt="过期测试问题？")

    import telegram_bot as tb
    from habit_store import SG_TZ

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)

    t0 = datetime.datetime(2026, 12, 17, 10, 0, tzinfo=SG_TZ)
    store.set_answering_oq(123456, "思考_过期测试.md", q_path, now=t0)

    # Advance clock past 2h TTL (2h 1m later)
    t_expired = t0 + datetime.timedelta(hours=2, minutes=1)
    monkeypatch.setattr(tb, "now_sg", lambda: t_expired)

    classify_called = []

    def fake_classify(text):
        classify_called.append(text)
        return "01_灵感速记"

    monkeypatch.setattr(tb, "classify_and_save", fake_classify)

    replies = []

    class FakeChat:
        id = 123456

    class FakeUserMessage:
        text = "买牛奶和鸡蛋"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeTextUpdate:
        effective_chat = FakeChat()
        message = FakeUserMessage()
        effective_message = message
        callback_query = None

    class FakeContext:
        bot_data = {}
        # Even if stale in-memory user_data still exists without restart, 2h TTL must expire it
        user_data = {"answering_oq": {"filename": "思考_过期测试.md", "filepath": q_path, "full_content": "stale"}}

    ctx = FakeContext()
    asyncio.run(tb.handle_text(FakeTextUpdate(), ctx))

    assert classify_called == ["买牛奶和鸡蛋"]
    assert "answering_oq" not in ctx.user_data
    assert store.get_answering_oq(123456, now=t_expired) is None
    q_text = open(q_path, "r", encoding="utf-8").read()
    assert "状态: 持续迭代" in q_text
    assert "买牛奶和鸡蛋" not in q_text


def test_text_and_voice_during_quiz_generation_wait_not_classified(monkeypatch, tmp_path):
    """Text or voice messages received while quiz generation is still in flight must NOT go to
    classify_and_save; they should prompt the user to wait until the question appears."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    skills_dir = tmp_path / "05 技能库"
    oq_dir.mkdir(parents=True)
    skills_dir.mkdir(parents=True)
    (skills_dir / "第一性原理.md").write_text("# 第一性原理\n## 核心概念\n拆解到最基本事实。", encoding="utf-8")

    import telegram_bot as tb

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    monkeypatch.setattr(tb, "CARD_QUIZ_GENERATE_TIMEOUT_SECONDS", 2.0)

    def slow_gen(title, body):
        time.sleep(0.25)
        return f"围绕《{title}》拆解你最近的一个假设？"

    monkeypatch.setattr(tb, "_gemini_generate_card_question", slow_gen)

    classify_called = []
    monkeypatch.setattr(tb, "classify_and_save", lambda text: classify_called.append(text))

    voice_downloaded = []

    class FakeChat:
        id = 123456

    class FakeCardMessage:
        text = "🆕 新卡片 · 思维\n《第一性原理》\n💡 拆解到最基本事实。"

        async def reply_text(self, text, **kwargs):
            pass

    class FakeQuery:
        data = "card:quiz:inflight1"
        message = FakeCardMessage()

        async def answer(self, text="", show_alert=False):
            pass

    class FakeCallbackUpdate:
        effective_chat = FakeChat()
        callback_query = FakeQuery()

    text_replies = []
    voice_replies = []

    class FakeTextMessage:
        text = "我先说两句想法"

        async def reply_text(self, text, **kwargs):
            text_replies.append(text)

    class FakeTextUpdate:
        effective_chat = FakeChat()
        message = FakeTextMessage()
        effective_message = message
        callback_query = None

    class FakeVoiceObj:
        file_id = "voice_file_123"

    class FakeVoiceMessage:
        voice = FakeVoiceObj()

        async def reply_text(self, text, **kwargs):
            voice_replies.append(text)

    class FakeVoiceUpdate:
        effective_chat = FakeChat()
        message = FakeVoiceMessage()
        effective_message = message
        callback_query = None

    class FakeBot:
        async def get_file(self, file_id):
            voice_downloaded.append(file_id)
            raise AssertionError("Should not download voice while quiz generation is in flight")

    class FakeContext:
        bot_data = {}
        user_data = {}
        bot = FakeBot()

    async def run_concurrent():
        ctx = FakeContext()
        quiz_task = asyncio.create_task(tb.card_callback_handler(FakeCallbackUpdate(), ctx))
        await asyncio.sleep(0.05)
        await tb.handle_text(FakeTextUpdate(), ctx)
        await tb.handle_voice(FakeVoiceUpdate(), ctx)
        await quiz_task

    asyncio.run(run_concurrent())

    assert classify_called == []
    assert voice_downloaded == []
    assert any("等题目出来" in r for r in text_replies)
    assert any("等题目出来" in r for r in voice_replies)
