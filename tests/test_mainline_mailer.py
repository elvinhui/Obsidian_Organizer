import asyncio
import datetime
import os
import sys
from types import SimpleNamespace

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ
import mainline_mailer as mm
import shift_schedule as ss


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return self


class FakeUpdate:
    def __init__(self, chat_id, text=""):
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.effective_user = SimpleNamespace(id=chat_id)
        self.message = FakeMessage(text=text)
        self.effective_message = self.message
        self.callback_query = None


class FakeContext:
    def __init__(self, args=None, user_data=None):
        self.args = args or []
        self.user_data = user_data if user_data is not None else {}
        self.bot_data = {}


def _setup_bot(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    import telegram_bot as tb

    mainline_file = str(tmp_path / "mainline.json")
    monkeypatch.setattr(ss, "DEFAULT_MAINLINE_PATH", mainline_file)
    monkeypatch.setattr(
        tb,
        "load_mainline",
        lambda path=None: ss.load_mainline(path or mainline_file),
    )
    monkeypatch.setattr(
        tb,
        "save_mainline",
        lambda title, url=None, now=None, path=None: ss.save_mainline(
            title=title, url=url, now=now, path=path or mainline_file
        ),
    )
    return tb, mainline_file


def test_mainline_update_sends_email_via_command_and_weekly_edit_button(monkeypatch, tmp_path):
    tb, mainline_file = _setup_bot(monkeypatch, tmp_path)
    monkeypatch.setenv("SMTP_USER", "sender@gmail.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "app-pass-secret-1234")
    monkeypatch.delenv("MAINLINE_NOTIFY_TO", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_PORT", raising=False)

    # Seed an old mainline first
    ss.save_mainline(
        title="旧课程：S3 基础",
        url="https://example.com/old",
        now=datetime.datetime(2026, 12, 18, 10, 0, tzinfo=SG_TZ),
        path=mainline_file,
    )

    sent_records = []

    class FakeSMTPSSL:
        def __init__(self, host, port, timeout=None):
            self.host = host
            self.port = port
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb_arg):
            return False

        def login(self, user, password):
            self.logged_in = (user, password)

        def send_message(self, msg):
            sent_records.append(
                {
                    "host": self.host,
                    "port": self.port,
                    "subject": str(msg["Subject"]),
                    "from": str(msg["From"]),
                    "to": str(msg["To"]),
                    "body": msg.get_content(),
                }
            )

    monkeypatch.setattr(mm.smtplib, "SMTP_SSL", FakeSMTPSSL)

    # 1. /mainline command path
    u1 = FakeUpdate(123456, text="/mainline 新课程：VPC 网络 https://example.com/vpc")
    c1 = FakeContext(args=["新课程：VPC", "网络", "https://example.com/vpc"])
    asyncio.run(tb.mainline_command(u1, c1))

    assert len(sent_records) == 1
    rec1 = sent_records[0]
    assert rec1["host"] == "smtp.gmail.com"
    assert rec1["port"] == 465
    assert rec1["to"] == "elvinhui@muse.ai"
    assert rec1["subject"] == "[mainline] 新课程：VPC 网络"
    assert "旧标题：旧课程：S3 基础" in rec1["body"]
    assert "新标题：新课程：VPC 网络" in rec1["body"]
    assert "链接：https://example.com/vpc" in rec1["body"]
    assert "更新时间：" in rec1["body"]
    assert "已发送更新邮件至 elvinhui@muse.ai" in u1.message.replies[0][0]

    # 2. Weekly summary '更新主线' button path (editing_mainline=True -> handle_text)
    u2 = FakeUpdate(123456, text="新课程：IAM 权限实战")
    c2 = FakeContext(user_data={"editing_mainline": True})
    asyncio.run(tb.handle_text(u2, c2))

    assert len(sent_records) == 2
    rec2 = sent_records[1]
    assert rec2["to"] == "elvinhui@muse.ai"
    assert rec2["subject"] == "[mainline] 新课程：IAM 权限实战"
    assert "旧标题：新课程：VPC 网络" in rec2["body"]
    assert "新标题：新课程：IAM 权限实战" in rec2["body"]
    assert "已发送更新邮件至 elvinhui@muse.ai" in u2.message.replies[0][0]


def test_mainline_email_failure_does_not_raise_or_break_save(monkeypatch, tmp_path, caplog):
    tb, mainline_file = _setup_bot(monkeypatch, tmp_path)
    secret_pw = "very-secret-smtp-app-pw"
    monkeypatch.setenv("SMTP_USER", "sender@gmail.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", secret_pw)

    class BrokenSMTPSSL:
        def __init__(self, host, port, timeout=None):
            pass

        def __enter__(self):
            raise ConnectionRefusedError("SMTP server refused connection")

        def __exit__(self, exc_type, exc, tb_arg):
            return False

    monkeypatch.setattr(mm.smtplib, "SMTP_SSL", BrokenSMTPSSL)

    u = FakeUpdate(123456, text="/mainline 故障演练主线")
    c = FakeContext(args=["故障演练主线"])
    asyncio.run(tb.mainline_command(u, c))

    # Mainline MUST still be saved cleanly despite SMTP failure
    saved = ss.load_mainline(mainline_file)
    assert saved is not None
    assert saved["title"] == "故障演练主线"

    # Reply mentions both save success and email failure without throwing or leaking password
    reply_text = u.message.replies[0][0]
    assert "✅ 主线已更新：故障演练主线" in reply_text
    assert "邮件通知发送失败" in reply_text
    assert "ConnectionRefusedError" in reply_text
    assert secret_pw not in reply_text
    assert all(secret_pw not in rec.getMessage() for rec in caplog.records)


def test_mainline_email_unconfigured_reports_explicit_notice(monkeypatch, tmp_path):
    tb, mainline_file = _setup_bot(monkeypatch, tmp_path)
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_APP_PASSWORD", raising=False)

    u = FakeUpdate(123456, text="/mainline 未配置邮件测试")
    c = FakeContext(args=["未配置邮件测试"])
    asyncio.run(tb.mainline_command(u, c))

    # Mainline is saved, and reply explicitly states '邮件桥未配置'
    saved = ss.load_mainline(mainline_file)
    assert saved is not None
    assert saved["title"] == "未配置邮件测试"

    reply_text = u.message.replies[0][0]
    assert "✅ 主线已更新：未配置邮件测试" in reply_text
    assert "邮件桥未配置" in reply_text
