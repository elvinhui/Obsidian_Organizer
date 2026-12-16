import datetime
import logging
import os
import sys
from unittest.mock import MagicMock

import pytest

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import config as src_config
import daily_digest


def test_v2_pipeline_config_defaults(monkeypatch):
    for key in (
        "ENABLE_IDEA_TO_PROJECT",
        "ENABLE_ANKI",
        "ENABLE_WEEKLY_DIGEST",
        "ENABLE_PROJECT_EXPLORER",
        "ENABLE_LAAP",
        "ENABLE_ASSET_RADAR",
        "SKILL_MERGER_INTERVAL_DAYS",
        "AUTO_LINKER_INTERVAL_DAYS",
        "POLAR_STAR_INTERVAL_DAYS",
        "MAX_DAILY_REVIEWS",
    ):
        monkeypatch.delenv(key, raising=False)

    cfg = src_config.get_pipeline_config()
    assert cfg["enable_idea_to_project"] is True
    assert cfg["idea_to_project_interval_days"] == 7
    assert cfg["enable_anki"] is False
    assert cfg["enable_weekly_digest"] is True
    assert cfg["enable_project_explorer"] is False
    assert cfg["enable_laap"] is False
    assert cfg["enable_asset_radar"] is False
    assert cfg["skill_merger_interval_days"] == 14
    assert cfg["auto_linker_interval_days"] == 7
    assert cfg["polar_star_interval_days"] == 7
    assert cfg["max_daily_reviews"] == 1


def test_daily_digest_weekly_filename_distinction(monkeypatch, tmp_path):
    monkeypatch.setattr(daily_digest, "DIGEST_DIR", str(tmp_path))
    monkeypatch.setattr(
        daily_digest,
        "get_recent_skill_cards",
        lambda days=1: [{"filename": "卡片A.md", "content": "内容", "modified": "2026-12-16 10:00"}],
    )
    monkeypatch.setattr(daily_digest, "generate_digest", lambda cards: "## 测试摘要")
    monkeypatch.setattr(daily_digest, "extract_and_save_open_questions", lambda text: None)

    weekly_path = daily_digest.generate_and_save_digest(days=7, weekly=True)
    daily_path = daily_digest.generate_and_save_digest(days=1, weekly=False)

    assert os.path.basename(weekly_path).startswith("知识周报_")
    assert os.path.basename(daily_path).startswith("知识日报_")
    assert os.path.exists(weekly_path)
    assert os.path.exists(daily_path)


def test_run_pipeline_v2_defaults_and_v1_rollback(monkeypatch, tmp_path, capsys):
    import main as pipeline_main

    # Mock all heavy side effects
    calls = []
    monkeypatch.setattr(pipeline_main, "process_conflict_resolution", lambda: calls.append("conflict"))
    monkeypatch.setattr(pipeline_main, "scan_inbox", lambda d: [])
    monkeypatch.setattr(pipeline_main, "process_ideas_to_projects", lambda: calls.append("ideas"))
    monkeypatch.setattr(pipeline_main, "process_anki_generation", lambda: calls.append("anki"))
    monkeypatch.setattr(
        pipeline_main,
        "generate_and_save_digest",
        lambda days=1, weekly=None: calls.append(("digest", days, weekly)) or "ok",
    )
    monkeypatch.setattr(pipeline_main, "explore_and_save", lambda: calls.append("explorer") or "ok")
    monkeypatch.setattr(pipeline_main, "process_skill_merging", lambda: calls.append("skill_merger"))
    monkeypatch.setattr(pipeline_main, "process_auto_linking", lambda: calls.append("auto_linker"))
    monkeypatch.setattr(pipeline_main, "process_spaced_review", lambda: calls.append("spaced_review") or "ok")
    monkeypatch.setattr(pipeline_main, "process_answered_questions", lambda: calls.append("open_questions"))
    monkeypatch.setattr(pipeline_main, "generate_weekly_cognitive_report", lambda: calls.append("weekly_report"))
    monkeypatch.setattr(pipeline_main, "run_daily_simulation", lambda: calls.append("laap"))
    monkeypatch.setattr(pipeline_main, "process_asset_radar", lambda: calls.append("asset_radar"))
    monkeypatch.setattr(pipeline_main, "generate_dashboard", lambda: calls.append("polar_star"))

    # Point vault dirs to empty tmp_path
    monkeypatch.setattr(src_config, "OBSIDIAN_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(src_config, "LAAP_FEEDBACK_DIR", str(tmp_path / "laap"))
    monkeypatch.setattr(src_config, "POLAR_STAR_DIR", str(tmp_path / "polar"))

    # Fake AuraEngine: records interval_days passed to should_run_task
    seen_intervals = {}

    class FakeAura:
        def should_run_task(self, name, interval_days=1):
            seen_intervals[name] = interval_days
            return True

        def record_task_run(self, name):
            pass

    monkeypatch.setattr(pipeline_main, "get_engine", lambda: FakeAura())

    # Freeze date to Wednesday 2026-12-16 (not Monday)
    class FixedDate(datetime.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 16)

    monkeypatch.setattr(pipeline_main.datetime, "date", FixedDate)

    # --- 1) v2 defaults ---
    for key in (
        "ENABLE_IDEA_TO_PROJECT",
        "ENABLE_ANKI",
        "ENABLE_WEEKLY_DIGEST",
        "ENABLE_PROJECT_EXPLORER",
        "ENABLE_LAAP",
        "ENABLE_ASSET_RADAR",
        "SKILL_MERGER_INTERVAL_DAYS",
        "AUTO_LINKER_INTERVAL_DAYS",
        "POLAR_STAR_INTERVAL_DAYS",
    ):
        monkeypatch.delenv(key, raising=False)

    pipeline_main.run_pipeline()
    captured = capsys.readouterr()

    assert "conflict" in calls
    assert "open_questions" in calls
    assert "spaced_review" in calls
    assert "anki" not in calls
    assert "explorer" not in calls
    assert "laap" not in calls
    assert "asset_radar" not in calls
    # Weekly digest runs on Wednesday when >=7 days since last run (no Monday lock-in)
    assert ("digest", 7, True) in calls
    assert seen_intervals["weekly_digest"] == 7
    assert seen_intervals["idea_to_project"] == 7
    assert seen_intervals["skill_merger"] == 14
    assert seen_intervals["auto_linker"] == 7
    assert seen_intervals["polar_star_dashboard"] == 7
    assert "Pipeline summary" in captured.err

    # --- 1b) When weekly_digest already ran within 7 days, it is skipped ---
    class RecentlyRanAura(FakeAura):
        def should_run_task(self, name, interval_days=1):
            seen_intervals[name] = interval_days
            return name != "weekly_digest"

    monkeypatch.setattr(pipeline_main, "get_engine", lambda: RecentlyRanAura())
    calls.clear()
    pipeline_main.run_pipeline()
    assert not any(isinstance(c, tuple) and c[0] == "digest" for c in calls)

    # Restore FakeAura for v1 rollback check
    monkeypatch.setattr(pipeline_main, "get_engine", lambda: FakeAura())

    # --- 2) Flip all switches back to v1 -> full v1 behavior ---
    calls.clear()
    seen_intervals.clear()
    monkeypatch.setenv("ENABLE_ANKI", "true")
    monkeypatch.setenv("ENABLE_WEEKLY_DIGEST", "false")
    monkeypatch.setenv("ENABLE_PROJECT_EXPLORER", "true")
    monkeypatch.setenv("ENABLE_LAAP", "true")
    monkeypatch.setenv("ENABLE_ASSET_RADAR", "true")
    monkeypatch.setenv("SKILL_MERGER_INTERVAL_DAYS", "3")
    monkeypatch.setenv("AUTO_LINKER_INTERVAL_DAYS", "1")
    monkeypatch.setenv("POLAR_STAR_INTERVAL_DAYS", "1")

    pipeline_main.run_pipeline()

    assert "anki" in calls
    assert ("digest", 1, False) in calls
    assert "explorer" in calls
    assert "laap" in calls
    assert "asset_radar" in calls
    assert seen_intervals["skill_merger"] == 3
    assert seen_intervals["auto_linker"] == 1
    assert seen_intervals["polar_star_dashboard"] == 1
