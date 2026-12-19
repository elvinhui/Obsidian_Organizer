import asyncio
import datetime
import os
import random
import sys
from types import SimpleNamespace

import pytest

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from habit_store import SG_TZ, HabitStore
from reading_thoughts import (
    READING_CARD_MIN_THOUGHTS,
    SEED_BOOK_AUTHOR,
    SEED_BOOK_FINISHED_DATE,
    SEED_BOOK_SUMMARY,
    SEED_BOOK_TITLE,
    ReadingThoughtStore,
    build_seed_weread_export_text,
    compute_thought_hash,
    format_ingest_reply,
    get_reading_card_rel_path,
    import_seed_book,
    is_weread_export,
    parse_single_text_thought,
    parse_single_voice_thought,
    parse_weread_export,
)


def _setup_bot(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:AAHfakeTokenForUnitTest1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")

    import telegram_bot as tb

    db_path = str(tmp_path / "habit.db")
    h_store = HabitStore(db_path)
    r_store = ReadingThoughtStore(db_path)
    monkeypatch.setattr(tb, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(tb, "habit_store", h_store)
    monkeypatch.setattr(tb, "reading_store", r_store)
    tb.debug_user_sessions.clear()
    return tb, h_store, r_store


class FakeMessage:
    def __init__(self, text="", voice=None):
        self.text = text
        self.voice = voice
        self.replies = []  # list of (text, kwargs)

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return self


class FakeUpdate:
    def __init__(self, chat_id, text="", voice=None):
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.effective_user = SimpleNamespace(id=chat_id)
        self.message = FakeMessage(text=text, voice=voice)
        self.effective_message = self.message
        self.callback_query = None


class FakeCallbackQuery:
    def __init__(self, data, message=None):
        self.data = data
        self.message = message or FakeMessage()
        self.answers = []
        self.markup_edits = []

    async def answer(self, text=None, **kwargs):
        self.answers.append((text, kwargs))

    async def edit_message_reply_markup(self, reply_markup=None):
        self.markup_edits.append(reply_markup)


class FakeCallbackUpdate:
    def __init__(self, chat_id, data, message=None):
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.effective_user = SimpleNamespace(id=chat_id)
        self.callback_query = FakeCallbackQuery(data=data, message=message)
        self.effective_message = self.callback_query.message


class FakeContext:
    def __init__(self):
        self.args = []
        self.user_data = {}
        self.bot_data = {}
        self.sent_messages = []

        class _Bot:
            def __init__(self, outer):
                self._outer = outer

            async def send_message(self, chat_id, text, **kwargs):
                self._outer.sent_messages.append({"chat_id": chat_id, "text": text, **kwargs})

            async def get_file(self, file_id):
                class _File:
                    async def download_to_drive(self, path):
                        with open(path, "wb") as f:
                            f.write(b"fake-ogg")

                return _File()

        self.bot = _Bot(self)


# ---------------------------------------------------------------------------
# 1. WeChat Read export parsing & detection
# ---------------------------------------------------------------------------
def test_weread_export_parses_11_seed_items_and_chapters():
    raw = build_seed_weread_export_text()
    assert is_weread_export(raw) is True

    parsed = parse_weread_export(raw)
    assert parsed["book"] == SEED_BOOK_TITLE
    assert parsed["author"] == SEED_BOOK_AUTHOR
    assert len(parsed["items"]) == 11
    assert parsed["items"][0]["chapter"] == ""
    assert parsed["items"][0]["created_at"] == "2026-12-19"
    assert parsed["items"][0]["thought"] == "慢下来，说不定有更好的解决方法。"
    assert "许多事在当下本来就没有解决方法" in parsed["items"][0]["quote"]
    assert parsed["items"][-1]["thought"] == "现在开始为小事做决定。"
    assert "来自微信读书" not in parsed["items"][-1]["quote"]


def test_weread_export_ignores_pure_highlights_and_handles_variants():
    sample = """深度工作
卡尔·纽波特
2个笔记

◆ 第一章 深度工作是有价值的

>> 这是一条没有想法的纯划线，不应该被当成想法写入。

2026/12/18 发表想法
专注力本身就是稀缺资产。
原文：深度工作能力日益稀缺，同时其在经济中的价值却与日俱增。

◆ 第二章 远离社交媒体

2026-12-19发表想法
减少工具切换比延长工时更有效。
原文：每次切换任务都会留下注意力残留。

-- 来自微信读书
"""
    assert is_weread_export(sample) is True
    parsed = parse_weread_export(sample)
    assert parsed["book"] == "深度工作"
    assert parsed["author"] == "卡尔·纽波特"
    assert len(parsed["items"]) == 2
    assert parsed["items"][0]["chapter"] == "第一章 深度工作是有价值的"
    assert parsed["items"][0]["created_at"] == "2026-12-18"
    assert parsed["items"][1]["chapter"] == "第二章 远离社交媒体"
    assert parsed["items"][1]["created_at"] == "2026-12-19"


def test_weread_single_share_without_fabiao_marker():
    share = """《纳瓦尔宝典》
把时间当成不可再生资源。

原文：如果你不能用时间换杠杆，就会一直卖时间。

——来自微信读书《纳瓦尔宝典》
"""
    assert is_weread_export(share) is True
    parsed = parse_weread_export(share)
    assert parsed["book"] == "纳瓦尔宝典"
    assert len(parsed["items"]) == 1
    assert parsed["items"][0]["thought"] == "把时间当成不可再生资源。"
    assert "杠杆" in parsed["items"][0]["quote"]


# ---------------------------------------------------------------------------
# 2. Deduplication (thought + quote hash)
# ---------------------------------------------------------------------------
def test_dedup_by_thought_and_quote_hash(tmp_path):
    store = ReadingThoughtStore(str(tmp_path / "habit.db"))
    raw = build_seed_weread_export_text()

    res1 = store.ingest_weread_export(raw)
    assert res1["added"] == 11
    assert res1["skipped"] == 0
    assert res1["total"] == 11

    # Re-pasting the exact same export adds 0
    res2 = store.ingest_weread_export(raw)
    assert res2["added"] == 0
    assert res2["skipped"] == 11
    assert res2["total"] == 11

    # Whitespace variations in thought/quote still hash identically
    assert compute_thought_hash("慢下来，  说不定有更好的解决方法。", "原文  A") == compute_thought_hash(
        "慢下来， 说不定有更好的解决方法。", "原文 A"
    )


# ---------------------------------------------------------------------------
# 3. Normal text not misclassified + single text/voice thoughts
# ---------------------------------------------------------------------------
def test_normal_text_not_misclassified_as_reading_thought(monkeypatch, tmp_path):
    tb, _, r_store = _setup_bot(monkeypatch, tmp_path)

    classified = []
    monkeypatch.setattr(tb, "classify_and_save", lambda text: classified.append(text) or "认知提升.md")

    normal_samples = [
        "今天下午去买菜顺便散步",
        "我的想法是明天早起跑步",
        "微信读书的会员快到期了记得续费",
        "原文链接 https://example.com/post",
    ]
    for sample in normal_samples:
        assert is_weread_export(sample) is False
        assert parse_single_text_thought(sample) is None
        u = FakeUpdate(123456, text=sample)
        asyncio.run(tb.handle_text(u, FakeContext()))

    assert classified == normal_samples
    assert r_store.get_latest_book() is None


def test_single_text_and_voice_thought_use_latest_book_and_skip_classify(monkeypatch, tmp_path):
    tb, _, r_store = _setup_bot(monkeypatch, tmp_path)

    classified = []
    monkeypatch.setattr(tb, "classify_and_save", lambda text: classified.append(text) or "认知提升.md")

    # Seed one book first so latest book is known
    r_store.ingest_single_thought("第一条想法", book="反脆弱")

    # 1. Text starting with '想法：'
    u_text = FakeUpdate(123456, text="想法：小试错比大计划更抗脆弱。")
    asyncio.run(tb.handle_text(u_text, FakeContext()))
    assert classified == []
    assert len(u_text.message.replies) == 1
    reply_txt, reply_kw = u_text.message.replies[0]
    assert reply_txt == "记下了 1 条，《反脆弱》累计 2 条"
    assert reply_kw.get("reply_markup") is None

    # 2. Voice transcript starting with '读书想法'
    monkeypatch.setattr(
        tb,
        "upload_and_process_with_gemini",
        lambda path, prompt: "读书想法，波动本身是信息来源，不要急着抹平它。",
    )
    assert parse_single_voice_thought("读书想法，波动本身是信息来源。") == "波动本身是信息来源。"
    assert parse_single_voice_thought("今天我有一些读书想法以后聊") is None

    u_voice = FakeUpdate(123456, voice=SimpleNamespace(file_id="v1"))
    asyncio.run(tb.handle_voice(u_voice, FakeContext()))
    assert classified == []
    final_txt, final_kw = u_voice.message.replies[-1]
    assert final_txt == "记下了 1 条，《反脆弱》累计 3 条"
    assert final_kw.get("reply_markup") is None


# ---------------------------------------------------------------------------
# 4. >= 5 thoughts trigger button & on-demand reading card sync
# ---------------------------------------------------------------------------
def test_five_thoughts_trigger_sync_button_and_not_before(monkeypatch, tmp_path):
    tb, _, r_store = _setup_bot(monkeypatch, tmp_path)

    synced_files = []

    def fake_rclone_write(local_path, dest_path):
        with open(local_path, "r", encoding="utf-8") as f:
            content = f.read()
        synced_files.append((dest_path, content))
        return True

    monkeypatch.setattr(tb, "rclone_write_new", fake_rclone_write)

    # Add 4 thoughts -> NO button, NO card generated
    r_store.upsert_book_meta("测试之书", author="作者甲", finished_date="2026-12-19")
    for i in range(1, 5):
        u = FakeUpdate(123456, text=f"想法：第 {i} 条测试想法")
        asyncio.run(tb.handle_text(u, FakeContext()))
        msg, kw = u.message.replies[0]
        assert msg == f"记下了 1 条，《测试之书》累计 {i} 条"
        assert "够生成读书卡了" not in msg
        assert kw.get("reply_markup") is None

    # Calling render_reading_card with < 5 MUST fail
    with pytest.raises(ValueError):
        r_store.render_reading_card("测试之书", require_min_thoughts=True)

    # Clicking callback manually when < 5 MUST refuse without writing
    book_id = r_store.get_book_meta("测试之书")["id"]
    cb_early = FakeCallbackUpdate(123456, f"rcard:sync:{book_id}")
    asyncio.run(tb.reading_card_callback_handler(cb_early, FakeContext()))
    assert synced_files == []
    assert any("不足 5 条" in (ans[0] or "") for ans in cb_early.callback_query.answers)

    # 5th thought -> triggers prompt line + inline button, STILL does not write until clicked
    u5 = FakeUpdate(123456, text="想法：第 5 条测试想法")
    asyncio.run(tb.handle_text(u5, FakeContext()))
    msg5, kw5 = u5.message.replies[0]
    assert "记下了 1 条，《测试之书》累计 5 条" in msg5
    assert "够生成读书卡了，要同步进 Obsidian 吗" in msg5
    markup = kw5.get("reply_markup")
    assert markup is not None
    cb_datas = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert f"rcard:sync:{book_id}" in cb_datas
    assert synced_files == []  # Not generated until button clicked!

    # Now user clicks sync button -> generates and syncs card
    cb_sync = FakeCallbackUpdate(123456, f"rcard:sync:{book_id}")
    asyncio.run(tb.reading_card_callback_handler(cb_sync, FakeContext()))
    assert len(synced_files) == 1
    dest_path, md_content = synced_files[0]
    assert dest_path.replace("\\", "/").endswith("07 洞见库_Insights/读书_测试之书.md")
    assert "## 📝 总复盘" in md_content
    # Summary was not set -> section must remain empty (nothing fabricated)
    after_summary = md_content.split("## 📝 总复盘", 1)[1].strip()
    assert after_summary == ""


# ---------------------------------------------------------------------------
# 5. Reading card structure & seed book (13 items + verbatim summary)
# ---------------------------------------------------------------------------
def test_seed_import_13_thoughts_and_reading_card_structure(tmp_path):
    store = ReadingThoughtStore(str(tmp_path / "habit.db"))
    res = import_seed_book(store)

    assert res["export_result"]["added"] == 11
    assert res["extra_result"]["added"] == 2
    assert res["total"] == 13

    # Re-running seed import is idempotent
    res_again = import_seed_book(store)
    assert res_again["export_result"]["added"] == 0
    assert res_again["extra_result"]["added"] == 0
    assert res_again["total"] == 13

    filename, md = store.render_reading_card(SEED_BOOK_TITLE, require_min_thoughts=True)
    rel_path = get_reading_card_rel_path(SEED_BOOK_TITLE)
    assert filename == f"读书_{SEED_BOOK_TITLE}.md"
    assert rel_path == f"07 洞见库_Insights/读书_{SEED_BOOK_TITLE}.md"
    assert not rel_path.endswith(" ")

    # Header metadata: book, author, finished date
    assert f"书名: {SEED_BOOK_TITLE}" in md
    assert f"作者: {SEED_BOOK_AUTHOR}" in md
    assert f"读完日期: {SEED_BOOK_FINISHED_DATE}" in md

    # Thought appears BEFORE quote blockquote
    t1 = "幸福感是自己的事，别人定义的幸福不一定是我的。"
    q1 = "> 幸福是高度个性化的"
    assert md.index(t1) < md.index(q1)

    t13 = "现在开始为小事做决定。"
    q13 = '> 小事"随便"，大事就失去了决断的能力'
    assert md.index(t13) < md.index(q13)

    # All 13 numbered entries present
    assert "### 1. 2026-12-17" in md
    assert "### 13. 2026-12-19" in md

    # Verbatim total summary present without alteration
    assert "## 📝 总复盘" in md
    assert SEED_BOOK_SUMMARY in md


# ---------------------------------------------------------------------------
# 6. Weekly review: 4-week non-repeat & omitted when empty
# ---------------------------------------------------------------------------
def test_weekly_review_four_week_no_repeat(tmp_path):
    store = ReadingThoughtStore(str(tmp_path / "habit.db"))
    store.ingest_single_thought("只做一件事，做到极致。", book="测试书")

    t0 = datetime.datetime(2026, 12, 20, 16, 0, tzinfo=SG_TZ)
    pick0 = store.pick_weekly_review_thought(now=t0, mark_shown=True)
    assert pick0 is not None
    assert pick0["thought"] == "只做一件事，做到极致。"

    # Weeks 1, 2, 3 (days 7, 14, 21) and even day 27 -> MUST NOT repeat
    for days_later in (7, 14, 21, 27):
        t_next = t0 + datetime.timedelta(days=days_later)
        assert store.pick_weekly_review_thought(now=t_next, mark_shown=True) is None

    # Week 4 (day 28) -> eligible again
    t_w4 = t0 + datetime.timedelta(days=28)
    pick_again = store.pick_weekly_review_thought(now=t_w4, mark_shown=True)
    assert pick_again is not None
    assert pick_again["id"] == pick0["id"]


def test_weekly_review_four_distinct_thoughts_over_four_weeks(tmp_path):
    store = ReadingThoughtStore(str(tmp_path / "habit.db"))
    for i in range(4):
        store.ingest_single_thought(f"想法内容 {i}", book="测试书")

    rng = random.Random(42)
    t0 = datetime.datetime(2026, 12, 20, 16, 0, tzinfo=SG_TZ)
    picked_ids = []
    for w in range(4):
        picked = store.pick_weekly_review_thought(
            now=t0 + datetime.timedelta(days=7 * w),
            mark_shown=True,
            rng=rng,
        )
        assert picked is not None
        picked_ids.append(picked["id"])

    assert len(set(picked_ids)) == 4


def test_weekly_summary_omits_reading_line_when_empty_and_includes_when_present(monkeypatch, tmp_path):
    tb, _, r_store = _setup_bot(monkeypatch, tmp_path)

    # Mock rclone report syncs & open_questions so weekly_summary_job runs purely offline
    monkeypatch.setattr(tb, "sync_weekly_habit_report", lambda d: ("习惯周报_2026-W51.md", True))
    monkeypatch.setattr(
        tb,
        "sync_weekly_screentime_report",
        lambda d: ("屏幕时间周报_2026-W51.md", False, {"has_data": False}),
    )
    monkeypatch.setattr(tb, "_count_weekly_pending_reviews", lambda d: 0)
    monkeypatch.setattr(tb, "now_sg", lambda: datetime.datetime(2026, 12, 20, 16, 0, tzinfo=SG_TZ))

    # 1. Empty reading_thoughts -> review line & buttons MUST NOT appear
    ctx_empty = FakeContext()
    asyncio.run(tb.weekly_summary_job(ctx_empty))
    assert len(ctx_empty.sent_messages) == 1
    msg_empty = ctx_empty.sent_messages[0]
    assert "读书复盘" not in msg_empty["text"]
    assert "这条这周用上了吗" not in msg_empty["text"]
    all_cb_empty = [
        btn.callback_data
        for row in msg_empty["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert not any(cb.startswith("rrev:") for cb in all_cb_empty)

    # 2. With reading thoughts -> review line & 3 buttons MUST appear inside the SAME single push
    import_seed_book(r_store)
    ctx_full = FakeContext()
    asyncio.run(tb.weekly_summary_job(ctx_full))
    assert len(ctx_full.sent_messages) == 1  # No extra push created!
    msg_full = ctx_full.sent_messages[0]
    assert "读书复盘" in msg_full["text"]
    assert "这条这周用上了吗" in msg_full["text"]

    rrev_buttons = [
        (btn.text, btn.callback_data)
        for row in msg_full["reply_markup"].inline_keyboard
        for btn in row
        if btn.callback_data.startswith("rrev:")
    ]
    assert len(rrev_buttons) == 3
    labels = [b[0] for b in rrev_buttons]
    assert any("用上了" in lb for lb in labels)
    assert any("没用上" in lb for lb in labels)
    assert any("跳过" in lb for lb in labels)

    # 3. Clicking '用上了' gives 1 concise confirmation sentence, no follow-up
    used_cb = next(cb for _, cb in rrev_buttons if cb.endswith(":used"))
    thought_id = int(used_cb.split(":")[1])
    cb_u = FakeCallbackUpdate(123456, used_cb)
    asyncio.run(tb.reading_review_callback_handler(cb_u, FakeContext()))
    assert len(cb_u.callback_query.message.replies) == 1
    conf_text = cb_u.callback_query.message.replies[0][0]
    assert "用上了" in conf_text
    assert "？" not in conf_text  # No follow-up question
    assert r_store.get_thought_by_id(thought_id)["last_review_status"] == "used"

    # 4. Preview helper also renders the review line cleanly without mutating cooldowns
    preview = tb.preview_weekly_summary(
        ref_now=datetime.datetime(2026, 12, 20, 16, 0, tzinfo=SG_TZ),
        store=r_store,
    )
    assert "读书复盘" in preview["text"]
    assert "这条这周用上了吗" in preview["text"]


def test_register_handlers_includes_reading_callbacks(monkeypatch, tmp_path):
    tb, _, _ = _setup_bot(monkeypatch, tmp_path)
    from telegram.ext import Application

    app = Application.builder().token("123456789:AAHfakeTokenForUnitTest1234567890").build()
    tb.register_handlers(app)
    callbacks = [getattr(h, "callback", None) for h in app.handlers[0]]
    assert tb.reading_card_callback_handler in callbacks
    assert tb.reading_review_callback_handler in callbacks
