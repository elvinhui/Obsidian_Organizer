import asyncio
import logging
import os
import sys

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)


def _load_tb(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    import telegram_bot as tb

    return tb


def test_non_whitelisted_chat_rejected_on_commands_messages_and_callbacks(monkeypatch, tmp_path):
    tb = _load_tb(monkeypatch)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111222")
    reg_file = tmp_path / "registered_users.json"
    monkeypatch.setattr(tb, "CHAT_ID_FILE", str(reg_file))

    replies = []
    cb_answers = []

    class FakeChat:
        def __init__(self, cid):
            self.id = cid

    class FakeMessage:
        text = "secret user message"

        async def reply_text(self, text, **kwargs):
            replies.append(text)

    class FakeQuery:
        data = "habit2:done:mainline"
        message = FakeMessage()

        async def answer(self, text="", show_alert=False):
            cb_answers.append((text, show_alert))

    class FakeUpdate:
        def __init__(self, cid, is_callback=False):
            self.effective_chat = FakeChat(cid)
            self.message = None if is_callback else FakeMessage()
            self.effective_message = self.message
            self.callback_query = FakeQuery() if is_callback else None

    class FakeContext:
        args = []
        user_data = {}
        bot_data = {}

    # Stranger chat_id=999999 must be rejected on /start, /debug_paths, handle_text, and callbacks
    called = []
    monkeypatch.setattr(tb, "classify_and_save", lambda txt: called.append("classify"))
    monkeypatch.setattr(tb.subprocess, "run", lambda *a, **kw: called.append("subprocess"))

    asyncio.run(tb.start(FakeUpdate(999999), FakeContext()))
    asyncio.run(tb.debug_paths(FakeUpdate(999999), FakeContext()))
    asyncio.run(tb.handle_text(FakeUpdate(999999), FakeContext()))
    asyncio.run(tb.habit_callback_handler(FakeUpdate(999999, is_callback=True), FakeContext()))

    assert called == []
    assert len(replies) == 3
    assert all("未经授权" in r for r in replies)
    assert len(cb_answers) == 1 and "未经授权" in cb_answers[0][0]
    assert not reg_file.exists()
    assert tb.get_registered_users() == [111222]

    # Whitelisted chat_id=111222 is allowed
    replies.clear()
    asyncio.run(tb.start(FakeUpdate(111222), FakeContext()))
    assert len(replies) == 1
    assert "未经授权" not in replies[0]


def test_token_redaction_filter_and_httpx_warning_level(monkeypatch):
    tb = _load_tb(monkeypatch)
    assert logging.getLogger("httpx").level == logging.WARNING

    f = tb.TokenRedactionFilter()
    secret_url = "https://api.telegram.org/bot987654321:AAH_SuperSecretTokenValue123456/getUpdates"

    rec1 = logging.LogRecord("test", logging.INFO, __file__, 1, f"Calling {secret_url}", (), None)
    assert f.filter(rec1) is True
    assert "AAH_SuperSecretTokenValue123456" not in rec1.getMessage()
    assert "bot<REDACTED>" in rec1.getMessage()

    rec2 = logging.LogRecord("test", logging.INFO, __file__, 2, "URL=%s", (secret_url,), None)
    assert f.filter(rec2) is True
    assert "AAH_SuperSecretTokenValue123456" not in rec2.getMessage()
    assert "bot<REDACTED>" in rec2.getMessage()
