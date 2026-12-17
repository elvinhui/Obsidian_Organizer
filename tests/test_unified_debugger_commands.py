import asyncio
import datetime
import os
import sys
from types import SimpleNamespace

from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import Application, ConversationHandler

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import HabitStore


def _setup_bot_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    import telegram_bot as tb

    store = HabitStore(str(tmp_path / "habit.db"))
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", store)
    tb.debug_user_sessions.clear()
    return tb, store


def test_whitelist_allows_debug_court_route(monkeypatch, tmp_path):
    tb, _ = _setup_bot_env(monkeypatch, tmp_path)

    # Mock shared Gemini client (reused by /court)
    fake_models_calls = []

    class FakeModels:
        def generate_content(self, model, contents, config=None):
            fake_models_calls.append((model, contents))
            return SimpleNamespace(text=f"mock-reply-{len(fake_models_calls)}")

    fake_client = SimpleNamespace(models=FakeModels())
    monkeypatch.setattr(tb, "client", fake_client)

    archived_paths = []
    monkeypatch.setattr(
        tb,
        "rclone_write_new",
        lambda local_path, dest_path: archived_paths.append(dest_path) or True,
    )

    class FakeStatusMsg:
        def __init__(self):
            self.edited = []

        async def edit_text(self, text, **kwargs):
            self.edited.append(text)

    class FakeMessage:
        def __init__(self, text):
            self.text = text
            self.replies = []
            self.status_msg = FakeStatusMsg()

        async def reply_text(self, text, **kwargs):
            self.replies.append(text)
            return self.status_msg

    class FakeUpdate:
        def __init__(self, chat_id, text):
            self.effective_chat = SimpleNamespace(id=chat_id)
            self.effective_user = SimpleNamespace(id=chat_id)
            self.message = FakeMessage(text)
            self.effective_message = self.message
            self.callback_query = None

    class FakeContext:
        def __init__(self, args=None):
            self.args = args or []
            self.user_data = {}
            self.bot_data = {}

    # 1. /debug allowed
    u_debug = FakeUpdate(123456, "/debug")
    state = asyncio.run(tb.debug_start(u_debug, FakeContext()))
    assert state == tb.DEBUG_WAITING_FOR_WORRY
    assert any("认知调试器" in r for r in u_debug.message.replies)

    # 2. /court allowed + reuses shared client + archives to 03 资产库_Areas/投资建议
    u_court = FakeUpdate(123456, "/court 美股科技股")
    asyncio.run(tb.handle_court(u_court, FakeContext(args=["美股科技股"])))
    assert len(fake_models_calls) == 3
    assert len(archived_paths) == 1
    assert os.path.normpath("03 资产库_Areas/投资建议") in os.path.normpath(archived_paths[0])
    assert any("决策沙盘法庭" in t for t in u_court.message.status_msg.edited)

    # 3. /route allowed + passes shared client
    router_clients = []
    import src.semantic_router.matcher as sr_matcher
    import src.semantic_router.engine as sr_engine

    monkeypatch.setattr(
        sr_matcher,
        "find_best_prompt",
        lambda q, api_key=None, client=None: router_clients.append(("match", client)) or ("01_深度破局.md", 0.9123),
    )
    monkeypatch.setattr(sr_engine, "render_prompt", lambda fp, text: f"rendered:{text}")
    monkeypatch.setattr(
        sr_engine,
        "execute_prompt",
        lambda prompt, api_key=None, client=None: router_clients.append(("exec", client)) or "最终洞察结果",
    )

    u_route = FakeUpdate(123456, "/route 最近工作很焦虑")
    asyncio.run(tb.handle_route(u_route, FakeContext()))
    assert router_clients == [("match", fake_client), ("exec", fake_client)]
    assert any("最终洞察结果" in r for r in u_route.message.replies)


def test_non_whitelist_rejected_on_debug_court_route(monkeypatch, tmp_path):
    tb, _ = _setup_bot_env(monkeypatch, tmp_path)

    rclone_calls = []
    monkeypatch.setattr(tb, "rclone_write_new", lambda *a, **kw: rclone_calls.append(a))

    router_calls = []
    import src.semantic_router.matcher as sr_matcher
    monkeypatch.setattr(sr_matcher, "find_best_prompt", lambda *a, **kw: router_calls.append(a))

    class FakeMessage:
        def __init__(self, text):
            self.text = text
            self.replies = []

        async def reply_text(self, text, **kwargs):
            self.replies.append(text)

    class FakeUpdate:
        def __init__(self, chat_id, text):
            self.effective_chat = SimpleNamespace(id=chat_id)
            self.effective_user = SimpleNamespace(id=chat_id)
            self.message = FakeMessage(text)
            self.effective_message = self.message
            self.callback_query = None

    class FakeContext:
        def __init__(self, args=None):
            self.args = args or []
            self.user_data = {}
            self.bot_data = {}

    u_debug = FakeUpdate(999999, "/debug")
    assert asyncio.run(tb.debug_start(u_debug, FakeContext())) is None
    assert any("未经授权" in r for r in u_debug.message.replies)

    u_court = FakeUpdate(999999, "/court 是否加仓")
    asyncio.run(tb.handle_court(u_court, FakeContext(args=["是否加仓"])))
    assert any("未经授权" in r for r in u_court.message.replies)
    assert rclone_calls == []

    u_route = FakeUpdate(999999, "/route 帮我分析")
    asyncio.run(tb.handle_route(u_route, FakeContext()))
    assert any("未经授权" in r for r in u_route.message.replies)
    assert router_calls == []

    u_cancel = FakeUpdate(999999, "/cancel")
    assert asyncio.run(tb.debug_cancel(u_cancel, FakeContext())) is None
    assert any("未经授权" in r for r in u_cancel.message.replies)


def test_debug_conversation_blocks_classify_and_answering_oq_and_recovers_after_cancel(monkeypatch, tmp_path):
    """End-to-end PTB Application dispatch test:
    - ConversationHandler is registered before generic text/voice handlers.
    - While /debug is active, normal text goes to Socrates (NOT classify_and_save, NOT answering_oq).
    - After /cancel, normal text resumes standard handle_text -> classify_and_save flow.
    """
    tb, store = _setup_bot_env(monkeypatch, tmp_path)

    # Plant an active answering_oq to prove /debug conversation takes priority over it
    oq_dir = tmp_path / "03 资产库_Areas" / "开放性思考"
    oq_dir.mkdir(parents=True)
    oq_path = oq_dir / "思考_测试.md"
    oq_path.write_text("---\n状态: 持续迭代\n---\n> **一句话回答：** \n", encoding="utf-8")
    store.set_answering_oq(123456, "思考_测试.md", str(oq_path))

    # Mock shared Gemini client for Socrates responses
    class FakeModels:
        def generate_content(self, model, contents, config=None):
            return SimpleNamespace(text="请具体说说最近发生的一个场景？")

    monkeypatch.setattr(tb, "client", SimpleNamespace(models=FakeModels()))

    classify_called = []

    def fake_classify(text):
        classify_called.append(text)
        return "01_灵感速记"

    monkeypatch.setattr(tb, "classify_and_save", fake_classify)

    sent_texts = []

    async def run_flow():
        app = Application.builder().token("123456789:AAHfakeTokenForUnitTest1234567890").build()
        tb.register_handlers(app)

        # Verify handler priority order in group 0
        group0 = app.handlers[0]
        conv_idx = next(i for i, h in enumerate(group0) if isinstance(h, ConversationHandler))
        text_idx = next(i for i, h in enumerate(group0) if getattr(h, "callback", None) is tb.handle_text)
        voice_idx = next(i for i, h in enumerate(group0) if getattr(h, "callback", None) is tb.handle_voice)
        assert conv_idx < text_idx
        assert conv_idx < voice_idx

        # Stub bot network calls (ExtBot instances are frozen in PTB v21)
        async def fake_send_message(self, chat_id, text, **kwargs):
            sent_texts.append(text)
            return Message(
                message_id=999,
                date=datetime.datetime.now(datetime.timezone.utc),
                chat=Chat(id=chat_id, type="private"),
                text=text,
            )

        monkeypatch.setattr(type(app.bot), "send_message", fake_send_message)
        # Skip real Telegram getMe network call by marking bot as initialized
        app.bot._bot_user = User(id=1, first_name="obsidiancrawler", is_bot=True, username="obsidiancrawler")
        app._initialized = True

        uid = 100

        def make_update(text: str) -> Update:
            nonlocal uid
            uid += 1
            entities = None
            if text.startswith("/"):
                cmd_len = len(text.split()[0])
                entities = (MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=cmd_len),)
            msg = Message(
                message_id=uid,
                date=datetime.datetime.now(datetime.timezone.utc),
                chat=Chat(id=123456, type="private"),
                from_user=User(id=123456, first_name="Tester", is_bot=False),
                text=text,
                entities=entities,
            )
            msg.set_bot(app.bot)
            return Update(update_id=uid, message=msg)

        # 1. Start /debug
        await app.process_update(make_update("/debug"))
        assert any("认知调试器" in t for t in sent_texts)

        # 2. Send worry text -> MUST go to /debug, NOT classify_and_save, NOT answering_oq
        sent_texts.clear()
        await app.process_update(make_update("最近项目排期太紧让我很焦虑"))
        assert classify_called == []
        assert "状态: 持续迭代" in oq_path.read_text(encoding="utf-8")
        assert any("苏格拉底" in t for t in sent_texts)

        # 3. Follow-up round text -> STILL in /debug
        sent_texts.clear()
        await app.process_update(make_update("主要是担心上线出 bug"))
        assert classify_called == []
        assert "状态: 持续迭代" in oq_path.read_text(encoding="utf-8")
        assert any("苏格拉底" in t for t in sent_texts)

        # 4. /cancel -> exits /debug session
        sent_texts.clear()
        await app.process_update(make_update("/cancel"))
        assert any("会话已结束" in t for t in sent_texts)
        assert 123456 not in tb.debug_user_sessions

        # 5. Clear answering_oq and send normal text -> MUST resume classify_and_save
        store.clear_answering_oq(123456)
        sent_texts.clear()
        await app.process_update(make_update("记录一条普通灵感"))
        assert classify_called == ["记录一条普通灵感"]
        assert any("已成功分类并记录到" in t for t in sent_texts)

    asyncio.run(run_flow())


def test_debugger_bot_file_removed():
    assert not os.path.exists(os.path.join(BOT_DIR, "debugger_bot.py"))


def test_start_still_routes_to_original_start_handler(monkeypatch, tmp_path):
    """/start must stay bound to telegram_bot.start and MUST NOT enter /debug ConversationHandler."""
    tb, _ = _setup_bot_env(monkeypatch, tmp_path)

    classify_called = []
    monkeypatch.setattr(tb, "classify_and_save", lambda text: classify_called.append(text) or "01_灵感速记")
    sent_texts = []

    async def run_flow():
        app = Application.builder().token("123456789:AAHfakeTokenForUnitTest1234567890").build()
        tb.register_handlers(app)

        # Verify ConversationHandler entry_points only binds /debug (not /start)
        conv = next(h for h in app.handlers[0] if isinstance(h, ConversationHandler))
        entry_cmds = {cmd for ep in conv.entry_points for cmd in getattr(ep, "commands", ())}
        assert entry_cmds == {"debug"}

        async def fake_send_message(self, chat_id, text, **kwargs):
            sent_texts.append(text)
            return Message(
                message_id=999,
                date=datetime.datetime.now(datetime.timezone.utc),
                chat=Chat(id=chat_id, type="private"),
                text=text,
            )

        monkeypatch.setattr(type(app.bot), "send_message", fake_send_message)
        app.bot._bot_user = User(id=1, first_name="obsidiancrawler", is_bot=True, username="obsidiancrawler")
        app._initialized = True

        uid = 200

        def make_update(text: str) -> Update:
            nonlocal uid
            uid += 1
            entities = None
            if text.startswith("/"):
                cmd_len = len(text.split()[0])
                entities = (MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=cmd_len),)
            msg = Message(
                message_id=uid,
                date=datetime.datetime.now(datetime.timezone.utc),
                chat=Chat(id=123456, type="private"),
                from_user=User(id=123456, first_name="Tester", is_bot=False),
                text=text,
                entities=entities,
            )
            msg.set_bot(app.bot)
            return Update(update_id=uid, message=msg)

        await app.process_update(make_update("/start"))
        assert sent_texts
        assert not any("认知调试器" in t for t in sent_texts)

        # Normal text after /start must go to classify_and_save (not hijacked by /debug)
        await app.process_update(make_update("启动后的普通笔记"))
        assert classify_called == ["启动后的普通笔记"]

    asyncio.run(run_flow())


def test_debug_generation_does_not_block_other_callbacks(monkeypatch, tmp_path):
    """Slow Gemini call inside /debug runs in a worker thread (asyncio.to_thread),
    so concurrent callbacks (e.g. card:read:) finish immediately without blocking."""
    import time

    tb, store = _setup_bot_env(monkeypatch, tmp_path)
    events = []

    class SlowModels:
        def generate_content(self, model, contents, config=None):
            time.sleep(0.30)
            events.append("debug_done")
            return SimpleNamespace(text="第1轮追问：具体是什么事件？")

    monkeypatch.setattr(tb, "client", SimpleNamespace(models=SlowModels()))

    class FakeDebugMsg:
        text = "最近压力很大"

        async def reply_text(self, text, **kwargs):
            pass

    class FakeDebugUpdate:
        effective_chat = SimpleNamespace(id=123456)
        effective_user = SimpleNamespace(id=123456)
        message = FakeDebugMsg()
        effective_message = message
        callback_query = None

    class FakeCardMsg:
        text = "🆕 新卡片 · 思维\n《反脆弱》\n💡 从波动中获益。"

        async def reply_text(self, text, **kwargs):
            pass

    class FakeCardQuery:
        data = "card:read:abc123"
        message = FakeCardMsg()

        async def answer(self, text="", show_alert=False):
            events.append("card_read_done")

    class FakeCardUpdate:
        effective_chat = SimpleNamespace(id=123456)
        callback_query = FakeCardQuery()

    class FakeContext:
        bot_data = {}
        user_data = {}

    async def run_concurrent():
        ctx = FakeContext()
        debug_task = asyncio.create_task(tb.debug_receive_worry(FakeDebugUpdate(), ctx))
        await asyncio.sleep(0.05)
        await tb.card_callback_handler(FakeCardUpdate(), ctx)
        await debug_task

    asyncio.run(run_concurrent())

    # card:read MUST finish while /debug Gemini call is still sleeping in worker thread
    assert events == ["card_read_done", "debug_done"]
    assert store.is_card_read("反脆弱")


def test_debug_conversation_timeout_clears_session_and_resumes_classify(monkeypatch, tmp_path):
    """When /debug conversation times out (30m default, scaled in test), PTB automatically
    ends the conversation, clears debug_user_sessions, and subsequent text resumes classify_and_save."""
    tb, _ = _setup_bot_env(monkeypatch, tmp_path)

    assert tb.DEBUG_CONVERSATION_TIMEOUT_SECONDS == 30 * 60
    monkeypatch.setattr(tb, "DEBUG_CONVERSATION_TIMEOUT_SECONDS", 0.15)

    class FakeModels:
        def generate_content(self, model, contents, config=None):
            return SimpleNamespace(text="请描述一个具体场景？")

    monkeypatch.setattr(tb, "client", SimpleNamespace(models=FakeModels()))

    classify_called = []
    monkeypatch.setattr(tb, "classify_and_save", lambda text: classify_called.append(text) or "01_灵感速记")
    sent_texts = []

    async def run_flow():
        app = Application.builder().token("123456789:AAHfakeTokenForUnitTest1234567890").build()
        tb.register_handlers(app)

        async def fake_send_message(self, chat_id, text, **kwargs):
            sent_texts.append(text)
            return Message(
                message_id=999,
                date=datetime.datetime.now(datetime.timezone.utc),
                chat=Chat(id=chat_id, type="private"),
                text=text,
            )

        monkeypatch.setattr(type(app.bot), "send_message", fake_send_message)
        app.bot._bot_user = User(id=1, first_name="obsidiancrawler", is_bot=True, username="obsidiancrawler")
        app._initialized = True

        await app.job_queue.start()
        try:
            uid = 300

            def make_update(text: str) -> Update:
                nonlocal uid
                uid += 1
                entities = None
                if text.startswith("/"):
                    cmd_len = len(text.split()[0])
                    entities = (MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=cmd_len),)
                msg = Message(
                    message_id=uid,
                    date=datetime.datetime.now(datetime.timezone.utc),
                    chat=Chat(id=123456, type="private"),
                    from_user=User(id=123456, first_name="Tester", is_bot=False),
                    text=text,
                    entities=entities,
                )
                msg.set_bot(app.bot)
                return Update(update_id=uid, message=msg)

            await app.process_update(make_update("/debug"))
            await app.process_update(make_update("半夜睡不着"))
            assert 123456 in tb.debug_user_sessions
            assert classify_called == []

            # Wait for conversation_timeout (0.15s) to fire
            await asyncio.sleep(0.35)
            assert 123456 not in tb.debug_user_sessions

            # Subsequent normal text must NOT be intercepted by /debug and must go to classify_and_save
            await app.process_update(make_update("超时后的普通想法"))
            assert classify_called == ["超时后的普通想法"]
        finally:
            await app.job_queue.stop()

    asyncio.run(run_flow())


def test_reply_markdown_safe_falls_back_to_plaintext_and_chunks_long_report(monkeypatch, tmp_path):
    """Unescaped Markdown BadRequest falls back to plain text; reports > 4096 chars are chunked."""
    from telegram.error import BadRequest

    tb, _ = _setup_bot_env(monkeypatch, tmp_path)

    sent = []

    class FakeMessage:
        async def reply_text(self, text, parse_mode=None, **kwargs):
            if parse_mode == "Markdown" and "bad_underscore_" in text:
                raise BadRequest("Can't parse entities: can't find end of the entity")
            sent.append((parse_mode, text))

    # 1. Markdown failure falls back cleanly to parse_mode=None
    asyncio.run(tb._reply_markdown_safe(FakeMessage(), "包含未转义 bad_underscore_ 的回复"))
    assert len(sent) == 1
    assert sent[0][0] is None
    assert "bad_underscore_" in sent[0][1]

    # 2. Long report (> 4096 chars) splits into multiple chunks <= 4000 chars each
    sent.clear()
    long_report = "\n".join(f"第 {i} 行内容：" + ("甲" * 80) for i in range(60))
    assert len(long_report) > 4096
    asyncio.run(tb._reply_markdown_safe(FakeMessage(), long_report))
    assert len(sent) >= 2
    assert all(len(text) <= 4000 for _, text in sent)
    assert "第 0 行内容" in sent[0][1]
    assert "第 59 行内容" in sent[-1][1]
