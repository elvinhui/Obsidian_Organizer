import asyncio
import datetime
import json
import os
import sys
from types import SimpleNamespace

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

import algo_tamer
import feed_sampler
from feed_sampler import (
    FeedAuthOrCaptchaError,
    FeedSampleStore,
    TARGET_CATEGORIES,
    classify_feed_items,
    classify_item_by_rules,
    run_feed_sample,
)
from habit_store import SG_TZ


def test_six_target_categories_and_distraction_rule_classification():
    samples = [
        ({"title": "普通人如何做指数基金定投实现复利增长", "author": "a1", "tags": ["理财"]}, "finance"),
        ({"title": "一口气看懂货币起源与东印度公司兴衰史", "author": "a2", "tags": ["金融史"]}, "business_history"),
        ({"title": "用第一性原理与思维模型提升决策质量", "author": "a3", "tags": ["认知"]}, "cognition"),
        ({"title": "中东地缘政治博弈与贸易战关税解读", "author": "a4", "tags": ["国际关系"]}, "politics"),
        ({"title": "资治通鉴里的唐宋朝代兴亡", "author": "a5", "tags": ["历史"]}, "history"),
        ({"title": "从图灵到 Transformer：人工智能史与大模型演进", "author": "a6", "tags": ["AI史"]}, "ai_history"),
        ({"title": "美女热舞穿搭直播间9块9好物推荐", "author": "a7", "tags": ["带货"]}, "distraction"),
    ]
    for item, expected_cat in samples:
        cat, src = classify_item_by_rules(item)
        assert cat == expected_cat, f"Expected {expected_cat} for {item['title']}, got {cat}"
        assert src == "rule"


def test_conspiracy_narrative_downgraded_to_neutral():
    conspiracy_items = [
        {"title": "金融背后的真相！资本如何操控普通人一生", "author": "x1", "tags": ["财商"]},
        {"title": "地缘政治幕后操控与普通人必须觉醒的底层逻辑", "author": "x2", "tags": ["政治"]},
        {"title": "普通人觉醒时刻：不让你知道的历史真相", "author": "x3", "tags": ["历史"]},
    ]
    classified = classify_feed_items(conspiracy_items, use_gemini=False)
    for it in classified:
        assert it["category"] == "neutral"
        assert it["source"] == "rule"


def test_unknown_item_when_title_and_tags_missing():
    raw = [
        {"title": "", "author": "", "tags": []},
        {"title": "   ", "author": "someone", "tags": []},
    ]
    classified = classify_feed_items(raw, use_gemini=False)
    for it in classified:
        assert it["category"] == "unknown"
        assert it["source"] == "unknown"


def test_gemini_batch_fallback_records_source():
    class FakeModels:
        def generate_content(self, model, contents):
            return SimpleNamespace(text=json.dumps({"0": "cognition", "1": "neutral"}))

    fake_client = SimpleNamespace(models=FakeModels())
    raw = [
        {"title": "今天去公园散步顺便聊聊看书体会", "author": "u1", "tags": []},
        {"title": "周末做了红烧肉和番茄炒蛋", "author": "u2", "tags": []},
    ]
    classified = classify_feed_items(raw, use_gemini=True, gemini_client=fake_client)
    assert classified[0]["category"] == "cognition"
    assert classified[0]["source"] == "gemini"
    assert classified[1]["category"] == "neutral"
    assert classified[1]["source"] == "gemini"


def test_same_day_resample_overwrites_sqlite_row(tmp_path):
    store = FeedSampleStore(str(tmp_path / "habit.db"))
    first_items = [
        {"title": "t1", "author": "a1", "tags": [], "category": "distraction", "source": "rule"},
        {"title": "t2", "author": "a2", "tags": [], "category": "distraction", "source": "rule"},
    ]
    store.save_sample("2026-12-16", first_items, sampled_at=datetime.datetime(2026, 12, 16, 21, 0, tzinfo=SG_TZ))
    row1 = store.get_sample("2026-12-16")
    assert row1["total_count"] == 2
    assert row1["distraction_count"] == 2
    assert row1["finance_count"] == 0

    # Same-day second run overwrites completely
    second_items = [
        {"title": "t3", "author": "a3", "tags": [], "category": "finance", "source": "rule"},
        {"title": "t4", "author": "a4", "tags": [], "category": "ai_history", "source": "gemini"},
        {"title": "", "author": "", "tags": [], "category": "unknown", "source": "unknown"},
    ]
    store.save_sample("2026-12-16", second_items, sampled_at=datetime.datetime(2026, 12, 16, 21, 30, tzinfo=SG_TZ))
    row2 = store.get_sample("2026-12-16")
    assert row2["total_count"] == 3
    assert row2["valid_count"] == 2
    assert row2["unknown_count"] == 1
    assert row2["finance_count"] == 1
    assert row2["ai_history_count"] == 1
    assert row2["distraction_count"] == 0
    assert len(row2["items"]) == 3


def test_weekly_summary_insufficient_samples_and_sufficient_with_wow(tmp_path):
    store = FeedSampleStore(str(tmp_path / "habit.db"))

    # Under 30 valid samples -> explicitly labeled 样本不足, no percentage calculated
    small_items = [
        {"title": f"v{i}", "author": "a", "tags": [], "category": "finance", "source": "rule"}
        for i in range(10)
    ]
    store.save_sample("2026-12-16", small_items)
    line_small = store.format_weekly_summary_line(datetime.date(2026, 12, 20))
    assert "样本不足" in line_small
    assert "%" not in line_small

    # Seed previous week (>= 30 valid): 10 target / 10 distraction / 20 neutral = 40 valid (25% target, 25% distraction)
    prev_items = (
        [{"title": f"p{i}", "author": "a", "tags": [], "category": "finance", "source": "rule"} for i in range(10)]
        + [{"title": f"d{i}", "author": "a", "tags": [], "category": "distraction", "source": "rule"} for i in range(10)]
        + [{"title": f"n{i}", "author": "a", "tags": [], "category": "neutral", "source": "rule"} for i in range(20)]
    )
    store.save_sample("2026-12-09", prev_items)

    # Seed current week (>= 30 valid): 6 categories (3 each = 18 target) + 6 distraction + 16 neutral = 40 valid
    # -> target 45.0% (+20.0pp), distraction 15.0% (-10.0pp)
    cur_items = []
    for cat in TARGET_CATEGORIES:
        for i in range(3):
            cur_items.append({"title": f"{cat}_{i}", "author": "a", "tags": [], "category": cat, "source": "rule"})
    cur_items += [{"title": f"d{i}", "author": "a", "tags": [], "category": "distraction", "source": "rule"} for i in range(6)]
    cur_items += [{"title": f"n{i}", "author": "a", "tags": [], "category": "neutral", "source": "rule"} for i in range(16)]
    store.save_sample("2026-12-16", cur_items)

    line_ok = store.format_weekly_summary_line(datetime.date(2026, 12, 20))
    assert "推荐流目标 45.0%" in line_ok
    assert "分心 15.0%" in line_ok
    for label in ("财商", "商业史", "认知", "政治", "历史", "AI史"):
        assert f"{label} 7.5%" in line_ok
    assert "+20.0pp" in line_ok
    assert "-10.0pp" in line_ok


def test_enable_algo_tamer_default_false(monkeypatch):
    monkeypatch.delenv("ENABLE_ALGO_TAMER", raising=False)
    monkeypatch.setattr(algo_tamer, "load_dotenv", lambda *a, **kw: None)
    assert algo_tamer.is_algo_tamer_enabled() is False

    monkeypatch.setenv("ENABLE_ALGO_TAMER", "true")
    assert algo_tamer.is_algo_tamer_enabled() is True


def test_captcha_stops_immediately_and_notifies_once(tmp_path, monkeypatch):
    alerts = []

    async def fake_scrape(*args, **kwargs):
        raise FeedAuthOrCaptchaError("captcha", "url=https://www.douyin.com/verify")

    monkeypatch.setattr(feed_sampler, "scrape_douyin_recommend_feed", fake_scrape)
    monkeypatch.setattr(feed_sampler, "_notify_telegram_once", lambda msg: alerts.append(msg) or True)

    res = asyncio.run(
        run_feed_sample(
            auth_file=str(tmp_path / "douyin_auth.json"),
            db_path=str(tmp_path / "habit.db"),
            use_gemini=False,
        )
    )
    assert res["ok"] is False
    assert res["error"] == "captcha"
    assert len(alerts) == 1
    assert "验证码" in alerts[0]


def test_login_text_with_yanzhengma_does_not_false_trigger_captcha():
    class FakePage:
        url = "https://www.douyin.com/?recommend=1"

        async def title(self):
            return "抖音-记录美好生活"

        async def evaluate(self, script, *args):
            if "querySelector" in script:
                return ""
            return "推荐 关注 朋友 我的 验证码登录 获取验证码 登录后查看更多精彩"

    # When feed items exist (collected_count > 0), '验证码登录' must NOT trigger captcha or login_expired
    result = asyncio.run(feed_sampler._detect_captcha_or_login_block(FakePage(), collected_count=5))
    assert result is None


def test_slider_captcha_container_triggers_with_signal_log_and_debug_files(tmp_path, caplog):
    import logging

    class FakeCaptchaPage:
        url = "https://www.douyin.com/?recommend=1"

        async def title(self):
            return "抖音安全验证"

        async def evaluate(self, script, *args):
            if "querySelector" in script:
                return "div#captcha_container.captcha_verify_container"
            return "请完成下列验证 拖动滑块"

        async def screenshot(self, path):
            with open(path, "wb") as f:
                f.write(b"PNG_FAKE_BYTES")

        async def content(self):
            return "<html><body>" + ("A" * 3000) + "</body></html>"

    with caplog.at_level(logging.WARNING, logger="feed_sampler"):
        raised = None
        try:
            asyncio.run(
                feed_sampler._raise_if_blocked(
                    FakeCaptchaPage(),
                    collected_count=5,
                    logs_dir=str(tmp_path),
                )
            )
        except FeedAuthOrCaptchaError as e:
            raised = e

    assert raised is not None
    assert raised.kind == "captcha"
    assert "dom:div#captcha_container.captcha_verify_container" in raised.detail
    assert "抖音安全验证" in raised.detail
    assert "https://www.douyin.com/?recommend=1" in raised.detail

    # Log must include matched signal, page title, and URL
    assert any(
        "dom:div#captcha_container.captcha_verify_container" in rec.message
        and "抖音安全验证" in rec.message
        for rec in caplog.records
    )

    # Debug .png and .html (<= 2000 chars) must be saved
    pngs = list(tmp_path.glob("captcha_debug_*.png"))
    htmls = list(tmp_path.glob("captcha_debug_*.html"))
    assert len(pngs) == 1
    assert len(htmls) == 1
    assert len(htmls[0].read_text(encoding="utf-8")) == 2000


def test_invisible_nocaptcha_iframe_does_not_trigger():
    seen_scripts = []

    class FakeNoCaptchaPage:
        url = "https://www.douyin.com/?recommend=1"

        async def title(self):
            return "抖音-记录美好生活"

        async def evaluate(self, script, *args):
            seen_scripts.append(script)
            if "querySelectorAll" in script:
                # Verify visibility & nocaptcha guard logic is present in the evaluated DOM check
                assert "nocaptcha" in script
                assert "rect.width > 0 && rect.height > 0" in script
                assert "display !== 'none'" in script
                assert "visibility !== 'hidden'" in script
                assert "opacity > 0" in script
                # Invisible iframe#nocaptcha-container is skipped -> returns ''
                return ""
            return "推荐 精选 关注 朋友 我的"

    result = asyncio.run(feed_sampler._detect_captcha_or_login_block(FakeNoCaptchaPage(), collected_count=5))
    assert result is None
    assert any("querySelectorAll" in s for s in seen_scripts)


def test_json_sync_upsert_overwrites_same_day_and_preserves_other_dates(tmp_path):
    db_path = str(tmp_path / "habit.db")
    store = FeedSampleStore(db_path)

    # Seed another date (2026-12-15) that MUST remain untouched
    other_day_items = [
        {"title": "other_fin", "author": "a0", "tags": ["理财"], "category": "finance", "source": "rule"},
        {"title": "other_hist", "author": "a1", "tags": ["历史"], "category": "history", "source": "rule"},
    ]
    store.save_sample("2026-12-15", other_day_items)

    # Export Day 1 JSON for 2026-12-18 (initial sample)
    json_path_1 = str(tmp_path / "sample_1.json")
    exported_1 = feed_sampler.export_sample_json(
        "2026-12-18",
        [
            {"title": "热舞带货", "author": "b1", "tags": ["带货"], "category": "distraction", "source": "rule"},
            {"title": "复利定投", "author": "b2", "tags": ["理财"], "category": "finance", "source": "rule"},
        ],
        json_path_1,
    )
    # Verify export JSON schema: sample_date + title/author/tags/category/subcategory/source
    assert exported_1["sample_date"] == "2026-12-18"
    assert exported_1["items"][0]["category"] == "distraction"
    assert exported_1["items"][0]["subcategory"] == ""
    assert exported_1["items"][1]["category"] == "target"
    assert exported_1["items"][1]["subcategory"] == "finance"
    assert set(exported_1["items"][1].keys()) == {"title", "author", "tags", "category", "subcategory", "source"}

    res1 = feed_sampler.import_sample_json(json_path_1, db_path=db_path)
    assert res1["ok"] is True
    assert store.get_sample("2026-12-18")["distraction_count"] == 1
    assert store.get_sample("2026-12-18")["finance_count"] == 1

    # Export updated JSON for the SAME date 2026-12-18 -> overwrites 2026-12-18 ONLY
    json_path_2 = str(tmp_path / "sample_2.json")
    feed_sampler.export_sample_json(
        "2026-12-18",
        [
            {"title": "AI大模型演进", "author": "c1", "tags": ["AI史"], "category": "ai_history", "source": "rule"},
            {"title": "思维模型", "author": "c2", "tags": ["认知"], "category": "cognition", "source": "gemini"},
            {"title": "", "author": "", "tags": [], "category": "unknown", "source": "unknown"},
        ],
        json_path_2,
    )
    res2 = feed_sampler.import_sample_json(json_path_2, db_path=db_path)
    assert res2["ok"] is True

    # 2026-12-18 was overwritten cleanly
    row_today = store.get_sample("2026-12-18")
    assert row_today["total_count"] == 3
    assert row_today["valid_count"] == 2
    assert row_today["unknown_count"] == 1
    assert row_today["ai_history_count"] == 1
    assert row_today["cognition_count"] == 1
    assert row_today["distraction_count"] == 0
    assert row_today["finance_count"] == 0

    # 2026-12-15 was NOT touched or overwritten
    row_other = store.get_sample("2026-12-15")
    assert row_other is not None
    assert row_other["total_count"] == 2
    assert row_other["finance_count"] == 1
    assert row_other["history_count"] == 1


def test_gemini_timeout_degrades_uncertain_to_unknown_and_keeps_rules():
    import time as _time

    class SlowModels:
        def generate_content(self, model, contents):
            _time.sleep(2.0)
            return SimpleNamespace(text='{"0": "cognition"}')

    slow_client = SimpleNamespace(models=SlowModels())
    raw = [
        {"title": "指数基金定投复利", "author": "a1", "tags": ["理财"]},  # rule -> finance
        {"title": "今天傍晚去湖边散步拍了云", "author": "a2", "tags": []},  # uncertain -> Gemini times out -> unknown
    ]
    classified = classify_feed_items(
        raw,
        use_gemini=True,
        gemini_client=slow_client,
        gemini_timeout_sec=0.1,
    )
    assert classified[0]["category"] == "finance"
    assert classified[0]["source"] == "rule"
    assert classified[1]["category"] == "unknown"
    assert classified[1]["source"] == "unknown"


def test_raw_json_save_and_reclassify_without_rescraping(tmp_path):
    raw_path = str(tmp_path / "raw_feed_2026-12-18.json")
    db_path = str(tmp_path / "habit.db")
    raw_items = [
        {"title": "普通人指数基金定投复利", "author": "a1", "tags": ["理财"]},
        {"title": "从图灵到 Transformer 人工智能史", "author": "a2", "tags": ["AI史"]},
    ]
    saved_path = feed_sampler.save_raw_sample_json("2026-12-18", raw_items, raw_path=raw_path)
    assert os.path.exists(saved_path)

    res = feed_sampler.reclassify_from_raw_json(saved_path, db_path=db_path, use_gemini=False)
    assert res["ok"] is True
    assert res["sufficient"] is False
    assert res["summary"]["counts"]["finance"] == 1
    assert res["summary"]["counts"]["ai_history"] == 1
    msg = feed_sampler.format_sync_confirmation_message(res)
    assert "样本不足" in msg


def test_short_drama_excluded_from_history():
    dramas = [
        {"title": "二旬新人自制AI大电影《燕然》合集纯享版 大唐安西元年仙道至尊", "author": "a1", "tags": ["大唐"]},
        {"title": "第一集 方正化入局·京营验武 #穿越大明 #明末 #大明", "author": "a2", "tags": ["穿越大明", "大明"]},
        {"title": "#寒门举人 第250集 顾正臣蓄势待发 #明朝 #历史", "author": "a3", "tags": ["历史"]},
    ]
    for it in dramas:
        cat, src = classify_item_by_rules(it)
        assert cat == "distraction", f"Expected distraction for {it['title']}, got {cat}"
        assert src == "rule"

    # Real history still classified as history
    real_hist = {"title": "如果我复原了圆明园，看看1860年那把火是谁烧了它", "author": "h1", "tags": ["历史"]}
    assert classify_item_by_rules(real_hist) == ("history", "rule")


def test_politics_tightened_and_motivational_goes_to_cognition():
    motivational = {
        "title": "当你觉得自己没有心气了，请读懂这一点 心气耗尽不是懒，心力低谷是自我校准期",
        "author": "m1",
        "tags": ["政治"],  # stray broad tag should NOT hijack motivational content into politics
    }
    assert classify_item_by_rules(motivational) == ("cognition", "rule")

    real_politics = {
        "title": "中东地缘政治与最新宏观政策解读：大国博弈走向",
        "author": "p1",
        "tags": ["国际局势"],
    }
    assert classify_item_by_rules(real_politics) == ("politics", "rule")


def test_ai_tool_review_is_neutral_while_ai_history_stays_target():
    ai_tool = {
        "title": "一句话出配音+音效+BGM？即梦SeedAudio1.5实测，超好用！",
        "author": "t1",
        "tags": ["即梦AI", "AI工具"],
    }
    assert classify_item_by_rules(ai_tool) == ("neutral", "rule")

    ai_hist = {
        "title": "从图灵到 Transformer：人工智能史与大模型产业变迁",
        "author": "h1",
        "tags": ["AI史"],
    }
    assert classify_item_by_rules(ai_hist) == ("ai_history", "rule")
