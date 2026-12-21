import datetime
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer

import pytest

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lightsail_bot"))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from screentime_store import ScreenTimeStore, classify_package, resolve_screentime_db_path


def test_resolve_screentime_db_path_relative_uses_bot_dir(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCREENTIME_DB_PATH", "screentime.db")
    resolved = resolve_screentime_db_path()
    assert os.path.normcase(resolved) == os.path.normcase(os.path.join(BOT_DIR, "screentime.db"))


def test_idempotent_upsert_and_day_summary(tmp_path):
    store = ScreenTimeStore(str(tmp_path / "screentime.db"))
    payload = {
        "date": "2026-12-15",
        "device": "Honor-Magic",
        "total_minutes": 150,
        "unlocks": 35,
        "apps": [
            {"package": "md.obsidian", "name": "Obsidian", "minutes": 40},
            {"package": "com.ss.android.ugc.aweme", "name": "抖音", "minutes": 60},
            {"package": "com.tencent.mm", "name": "微信", "minutes": 30},
            {"package": "com.unknown.app", "name": "神秘应用", "minutes": 20},
        ],
    }

    res1 = store.upsert_daily_usage(payload)
    assert res1["apps_saved"] == 4
    # Duplicate upload for same (date, device, package) must NOT double-count
    res2 = store.upsert_daily_usage(payload)
    assert res2["apps_saved"] == 4

    summary = store.get_day_summary("2026-12-15")
    assert summary["has_data"] is True
    assert summary["total_minutes"] == 150.0
    assert summary["unlocks"] == 35
    assert summary["by_category"] == {
        "core": 40.0,
        "essential": 30.0,
        "distraction": 60.0,
        "other": 20.0,
    }
    assert summary["distraction_pct"] == 40.0
    assert summary["top_apps"][0]["name"] == "抖音"


def test_weekly_rollup_and_unmapped_list(tmp_path):
    store = ScreenTimeStore(str(tmp_path / "screentime.db"))
    # Previous week (2026-12-10)
    store.upsert_daily_usage({
        "date": "2026-12-10",
        "device": "Honor",
        "apps": [{"package": "com.ss.android.ugc.aweme", "name": "抖音", "minutes": 100}],
    })
    # Current week (2026-12-14 Mon .. 2026-12-20 Sun -> 2026-W51)
    store.upsert_daily_usage({
        "date": "2026-12-14",
        "device": "Honor",
        "apps": [
            {"package": "md.obsidian", "name": "Obsidian", "minutes": 50},
            {"package": "com.ss.android.ugc.aweme", "name": "抖音", "minutes": 70},
            {"package": "com.custom.unmapped", "name": "未知工具", "minutes": 30},
        ],
    })

    filename, md = store.render_weekly_markdown(
        datetime.date(2026, 12, 16), ai_comment="本周核心时长提升，建议继续减少睡前刷短视频。"
    )
    assert filename == "屏幕时间周报_2026-W51.md"
    assert "com.custom.unmapped" in md
    assert "Top 5 App" in md
    assert "较上周" in md
    assert "本周简评" in md


def test_distraction_3_day_streak(tmp_path):
    store = ScreenTimeStore(str(tmp_path / "screentime.db"))
    for d in ("2026-12-14", "2026-12-15", "2026-12-16"):
        store.upsert_daily_usage({
            "date": d,
            "device": "Honor",
            "apps": [{"package": "com.ss.android.ugc.aweme", "name": "抖音", "minutes": 95}],
        })

    triggered, daily = store.check_distraction_streak(datetime.date(2026, 12, 16), limit_minutes=90)
    assert triggered is True
    assert len(daily) == 3

    triggered_high, _ = store.check_distraction_streak(datetime.date(2026, 12, 16), limit_minutes=120)
    assert triggered_high is False


def test_http_screentime_endpoint_auth_401_and_200(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setenv("SCREENTIME_API_KEY", "super-secret-test-key")

    import telegram_bot as tb

    test_store = ScreenTimeStore(str(tmp_path / "http_st.db"))
    monkeypatch.setattr(tb, "screentime_store", test_store)

    server = HTTPServer(("127.0.0.1", 0), tb.UsageStatsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        payload = json.dumps({
            "date": "2026-12-15",
            "device": "Honor",
            "total_minutes": 45,
            "unlocks": 12,
            "apps": [{"package": "md.obsidian", "name": "Obsidian", "minutes": 45}],
        }).encode("utf-8")

        # 1. Missing X-API-Key -> 401
        req_no_key = urllib.request.Request(
            f"http://127.0.0.1:{port}/screentime",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_no_key, timeout=5)
        assert exc_info.value.code == 401

        # 2. Wrong X-API-Key -> 401
        req_bad_key = urllib.request.Request(
            f"http://127.0.0.1:{port}/screentime",
            data=payload,
            headers={"Content-Type": "application/json", "X-API-Key": "wrong-key"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info2:
            urllib.request.urlopen(req_bad_key, timeout=5)
        assert exc_info2.value.code == 401

        # 3. Valid X-API-Key -> 200 and persisted
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/screentime",
            data=payload,
            headers={"Content-Type": "application/json", "X-API-Key": "super-secret-test-key"},
            method="POST",
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
            assert body["status"] == "ok"
            assert body["apps_saved"] == 1

        assert test_store.get_day_summary("2026-12-15")["total_minutes"] == 45.0
    finally:
        server.shutdown()
        server.server_close()


def test_http_screentime_logs_summary_without_api_key(monkeypatch, tmp_path, caplog):
    import logging

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    secret_key = "ultra-secret-st-key-98765"
    monkeypatch.setenv("SCREENTIME_API_KEY", secret_key)

    import telegram_bot as tb

    test_store = ScreenTimeStore(str(tmp_path / "http_st_log.db"))
    monkeypatch.setattr(tb, "screentime_store", test_store)

    server = HTTPServer(("127.0.0.1", 0), tb.UsageStatsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        caplog.set_level(logging.INFO, logger=tb.logger.name)
        payload = json.dumps({
            "date": "2026-12-20",
            "device": "HONOR-PTP-N49",
            "total_minutes": 120,
            "unlocks": 25,
            "apps": [
                {"package": "md.obsidian", "name": "Obsidian", "minutes": 70},
                {"package": "com.tencent.mm", "name": "微信", "minutes": 50},
            ],
        }).encode("utf-8")

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/screentime",
            data=payload,
            headers={"Content-Type": "application/json", "X-API-Key": secret_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200

        st_logs = [rec.getMessage() for rec in caplog.records if "[screentime]" in rec.getMessage()]
        assert len(st_logs) == 1
        line = st_logs[0]
        assert "received_at=" in line
        assert "date_range=2026-12-20" in line
        assert "count=2" in line
        # Secret API key MUST NEVER appear in any log record
        assert all(secret_key not in rec.getMessage() for rec in caplog.records)
    finally:
        server.shutdown()
        server.server_close()
