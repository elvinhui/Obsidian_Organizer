"""Local SQLite store, deterministic app categorization, and weekly rollup for Phase 2.6 screen time."""

from __future__ import annotations

import datetime
import json
import logging
import os
import sqlite3
from typing import Any

from habit_store import BOT_DIR, SG_TZ, now_sg

logger = logging.getLogger(__name__)

DEFAULT_CATEGORY_RULES: dict[str, list[str]] = {
    "core": [
        "md.obsidian",
        "com.termux",
        "com.ichi2.anki",
        "com.duolingo",
        "com.amazon.kindle",
        "com.tencent.weread",
        "com.notion.id",
    ],
    "essential": [
        "com.tencent.mm",
        "org.telegram.messenger",
        "com.whatsapp",
        "com.android.settings",
        "com.google.android.apps.maps",
        "com.eg.android.AlipayGphone",
        "com.grabtaxi.passenger",
        "com.android.chrome",
        "com.microsoft.emmx",
    ],
    "distraction": [
        "com.ss.android.ugc.aweme",
        "com.zhiliaoapp.musically",
        "com.xingin.xhs",
        "tv.danmaku.bili",
        "com.google.android.youtube",
        "com.instagram.android",
        "com.twitter.android",
        "com.reddit.frontpage",
        "com.zhihu.android",
    ],
}

CATEGORY_LABELS = {
    "core": "🎯 核心",
    "essential": "🛡️ 必需",
    "distraction": "📵 分心",
    "other": "📦 其他",
}


def resolve_screentime_db_path(db_path: str | None = None) -> str:
    """Resolve SCREENTIME_DB_PATH relative to lightsail_bot/ directory, never process CWD."""
    raw = db_path if db_path is not None else os.getenv("SCREENTIME_DB_PATH", "screentime.db")
    raw = (raw or "").strip() or "screentime.db"
    if os.path.isabs(raw):
        return raw
    return os.path.join(BOT_DIR, raw)


def load_category_map(config_path: str | None = None) -> dict[str, str]:
    """Load package -> category ('core'|'essential'|'distraction') mapping."""
    pkg_to_cat: dict[str, str] = {}
    for cat, pkgs in DEFAULT_CATEGORY_RULES.items():
        for pkg in pkgs:
            pkg_to_cat[pkg.strip().lower()] = cat

    target = config_path or os.path.join(BOT_DIR, "app_categories.json")
    if os.path.exists(target):
        try:
            with open(target, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for cat, pkgs in raw.items():
                    if cat in ("core", "essential", "distraction") and isinstance(pkgs, list):
                        for pkg in pkgs:
                            if isinstance(pkg, str) and pkg.strip():
                                pkg_to_cat[pkg.strip().lower()] = cat
        except Exception as e:
            logger.warning(f"Failed to load app categories from {target}: {e}")
    return pkg_to_cat


def classify_package(package: str, category_map: dict[str, str] | None = None) -> str:
    cmap = category_map if category_map is not None else load_category_map()
    return cmap.get((package or "").strip().lower(), "other")


class ScreenTimeStore:
    """SQLite persistence layer for daily per-app screen time usage."""

    def __init__(self, db_path: str | None = None, categories_path: str | None = None):
        self.db_path = resolve_screentime_db_path(db_path)
        self.categories_path = categories_path
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_app_usage (
                    date       TEXT NOT NULL,
                    device     TEXT NOT NULL,
                    package    TEXT NOT NULL,
                    name       TEXT NOT NULL,
                    minutes    REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (date, device, package)
                );
                CREATE TABLE IF NOT EXISTS daily_device_meta (
                    date          TEXT NOT NULL,
                    device        TEXT NOT NULL,
                    total_minutes REAL NOT NULL DEFAULT 0,
                    unlocks       INTEGER NOT NULL DEFAULT 0,
                    updated_at    TEXT NOT NULL,
                    PRIMARY KEY (date, device)
                );
                """
            )

    def upsert_daily_usage(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Idempotently upsert a daily usage payload from the Android agent.

        Expected JSON:
        {
          "date": "YYYY-MM-DD",
          "device": "honor-magic",
          "total_minutes": 185,
          "unlocks": 42,
          "apps": [{"package": "...", "name": "...", "minutes": 45}]
        }
        """
        date_str = str(payload.get("date") or "").strip()
        datetime.date.fromisoformat(date_str)  # raises ValueError if invalid

        device = str(payload.get("device") or "android").strip() or "android"
        apps = payload.get("apps")
        if not isinstance(apps, list):
            raise ValueError("Field 'apps' must be a list")

        unlocks = int(payload.get("unlocks") or 0)
        now_iso = now_sg().isoformat()

        saved = 0
        sum_minutes = 0.0
        with self._connect() as conn:
            for app in apps:
                if not isinstance(app, dict):
                    continue
                pkg = str(app.get("package") or "").strip()
                if not pkg:
                    continue
                name = str(app.get("name") or pkg).strip()
                minutes = max(0.0, float(app.get("minutes") or 0.0))
                sum_minutes += minutes
                conn.execute(
                    """
                    INSERT INTO daily_app_usage (date, device, package, name, minutes, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(date, device, package) DO UPDATE SET
                        name = excluded.name,
                        minutes = excluded.minutes,
                        updated_at = excluded.updated_at
                    """,
                    (date_str, device, pkg, name, minutes, now_iso),
                )
                saved += 1

            total_minutes = float(payload.get("total_minutes") if payload.get("total_minutes") is not None else sum_minutes)
            conn.execute(
                """
                INSERT INTO daily_device_meta (date, device, total_minutes, unlocks, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(date, device) DO UPDATE SET
                    total_minutes = excluded.total_minutes,
                    unlocks = excluded.unlocks,
                    updated_at = excluded.updated_at
                """,
                (date_str, device, total_minutes, unlocks, now_iso),
            )

        return {
            "date": date_str,
            "device": device,
            "apps_saved": saved,
            "total_minutes": round(total_minutes, 1),
            "unlocks": unlocks,
        }

    def get_day_summary(self, date_str: str) -> dict[str, Any]:
        """Aggregate single-day screen time stats across devices for /audit."""
        cmap = load_category_map(self.categories_path)
        with self._connect() as conn:
            app_rows = conn.execute(
                """
                SELECT package, MAX(name) AS name, SUM(minutes) AS minutes
                FROM daily_app_usage
                WHERE date = ?
                GROUP BY package
                ORDER BY minutes DESC
                """,
                (date_str,),
            ).fetchall()
            meta_row = conn.execute(
                """
                SELECT COALESCE(SUM(unlocks), 0) AS unlocks
                FROM daily_device_meta
                WHERE date = ?
                """,
                (date_str,),
            ).fetchone()

        by_cat = {"core": 0.0, "essential": 0.0, "distraction": 0.0, "other": 0.0}
        apps = []
        total_min = 0.0
        for r in app_rows:
            mins = float(r["minutes"] or 0.0)
            cat = classify_package(r["package"], cmap)
            by_cat[cat] += mins
            total_min += mins
            apps.append(
                {
                    "package": r["package"],
                    "name": r["name"],
                    "minutes": round(mins, 1),
                    "category": cat,
                }
            )

        distraction_pct = (by_cat["distraction"] / total_min * 100.0) if total_min > 0 else 0.0
        return {
            "date": date_str,
            "has_data": len(apps) > 0,
            "total_minutes": round(total_min, 1),
            "unlocks": int(meta_row["unlocks"]) if meta_row else 0,
            "by_category": {k: round(v, 1) for k, v in by_cat.items()},
            "distraction_pct": round(distraction_pct, 1),
            "top_apps": apps[:5],
        }

    def check_distraction_streak(
        self,
        ref_date: datetime.date,
        limit_minutes: float,
        streak_days: int = 3,
    ) -> tuple[bool, list[tuple[str, float]]]:
        """Return (triggered, [(date, distraction_min), ...]) if distraction exceeds limit for N consecutive days."""
        if limit_minutes <= 0:
            return False, []
        daily: list[tuple[str, float]] = []
        for offset in range(streak_days - 1, -1, -1):
            ds = (ref_date - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
            summary = self.get_day_summary(ds)
            dmin = summary["by_category"]["distraction"] if summary["has_data"] else 0.0
            daily.append((ds, dmin))
        triggered = all(m > limit_minutes for _, m in daily)
        return triggered, daily

    @staticmethod
    def _week_range(ref_date: datetime.date) -> list[datetime.date]:
        monday = ref_date - datetime.timedelta(days=ref_date.weekday())
        return [monday + datetime.timedelta(days=i) for i in range(7)]

    def get_week_summary(self, ref_date: datetime.date | None = None) -> dict[str, Any]:
        """Compute weekly screen time rollup (Monday..Sunday) plus previous week comparison."""
        target = ref_date or now_sg().date()
        cmap = load_category_map(self.categories_path)
        week_dates = self._week_range(target)
        date_strs = [d.strftime("%Y-%m-%d") for d in week_dates]

        prev_dates = self._week_range(target - datetime.timedelta(days=7))
        prev_start, prev_end = prev_dates[0].strftime("%Y-%m-%d"), prev_dates[-1].strftime("%Y-%m-%d")

        daily_totals: list[dict[str, Any]] = []
        by_cat = {"core": 0.0, "essential": 0.0, "distraction": 0.0, "other": 0.0}
        app_totals: dict[str, dict[str, Any]] = {}
        unmapped_apps: dict[str, dict[str, Any]] = {}

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT date, package, name, SUM(minutes) AS minutes
                FROM daily_app_usage
                WHERE date >= ? AND date <= ?
                GROUP BY date, package
                """,
                (date_strs[0], date_strs[-1]),
            ).fetchall()

            prev_row = conn.execute(
                """
                SELECT COALESCE(SUM(minutes), 0) AS total
                FROM daily_app_usage
                WHERE date >= ? AND date <= ?
                """,
                (prev_start, prev_end),
            ).fetchone()

        day_sum_map: dict[str, float] = {ds: 0.0 for ds in date_strs}
        day_dist_map: dict[str, float] = {ds: 0.0 for ds in date_strs}
        for r in rows:
            ds = r["date"]
            pkg = r["package"]
            name = r["name"]
            mins = float(r["minutes"] or 0.0)
            cat = classify_package(pkg, cmap)
            by_cat[cat] += mins
            if ds in day_sum_map:
                day_sum_map[ds] += mins
                if cat == "distraction":
                    day_dist_map[ds] += mins

            if pkg not in app_totals:
                app_totals[pkg] = {"package": pkg, "name": name, "minutes": 0.0, "category": cat}
            app_totals[pkg]["minutes"] += mins

            if cat == "other":
                if pkg not in unmapped_apps:
                    unmapped_apps[pkg] = {"package": pkg, "name": name, "minutes": 0.0}
                unmapped_apps[pkg]["minutes"] += mins

        weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        active_days = 0
        for idx, ds in enumerate(date_strs):
            tot = round(day_sum_map[ds], 1)
            dist = round(day_dist_map[ds], 1)
            if tot > 0:
                active_days += 1
            daily_totals.append(
                {
                    "date": ds,
                    "weekday": weekday_names[idx],
                    "total_minutes": tot,
                    "distraction_minutes": dist,
                }
            )

        total_min = round(sum(day_sum_map.values()), 1)
        prev_total = round(float(prev_row["total"] or 0.0), 1) if prev_row else 0.0
        avg_daily = round(total_min / active_days, 1) if active_days > 0 else 0.0
        distraction_pct = round((by_cat["distraction"] / total_min * 100.0), 1) if total_min > 0 else 0.0

        top_apps = sorted(app_totals.values(), key=lambda x: -x["minutes"])[:5]
        for a in top_apps:
            a["minutes"] = round(a["minutes"], 1)

        unmapped_list = sorted(unmapped_apps.values(), key=lambda x: -x["minutes"])[:10]
        for u in unmapped_list:
            u["minutes"] = round(u["minutes"], 1)

        iso_year, iso_week, _ = target.isocalendar()
        return {
            "iso_week": f"{iso_year}-W{iso_week:02d}",
            "start_date": date_strs[0],
            "end_date": date_strs[-1],
            "has_data": total_min > 0,
            "active_days": active_days,
            "total_minutes": total_min,
            "avg_daily_minutes": avg_daily,
            "prev_week_minutes": prev_total,
            "delta_minutes": round(total_min - prev_total, 1) if prev_total > 0 else None,
            "by_category": {k: round(v, 1) for k, v in by_cat.items()},
            "distraction_pct": distraction_pct,
            "daily": daily_totals,
            "top_apps": top_apps,
            "unmapped_apps": unmapped_list,
        }

    @staticmethod
    def fmt_hm(minutes: float) -> str:
        m = int(round(minutes))
        h, rem = divmod(m, 60)
        return f"{h}h{rem:02d}m" if h > 0 else f"{rem}m"

    def render_weekly_markdown(
        self,
        ref_date: datetime.date | None = None,
        ai_comment: str = "",
    ) -> tuple[str, str]:
        """Render weekly screen time report: 屏幕时间周报_YYYY-Www.md."""
        s = self.get_week_summary(ref_date)
        filename = f"屏幕时间周报_{s['iso_week']}.md"

        delta_str = "（无上周数据）"
        if s["delta_minutes"] is not None:
            sign = "+" if s["delta_minutes"] >= 0 else ""
            delta_str = f"较上周 {sign}{self.fmt_hm(abs(s['delta_minutes']))}"

        lines = [
            "---",
            f"周期: {s['iso_week']}",
            f"日期范围: {s['start_date']} ~ {s['end_date']}",
            "标签: #屏幕时间周报 #个人审计",
            "---",
            f"# 📱 屏幕时间周报（{s['iso_week']}）",
            "",
            f"- **本周总时长**：{self.fmt_hm(s['total_minutes'])}（记录 {s['active_days']} 天，日均 {self.fmt_hm(s['avg_daily_minutes'])}，{delta_str}）",
            f"- **分心类占比**：{s['distraction_pct']}%（{self.fmt_hm(s['by_category']['distraction'])}）",
            f"- **分类分布**：🎯 核心 {self.fmt_hm(s['by_category']['core'])} · 🛡️ 必需 {self.fmt_hm(s['by_category']['essential'])} · 📵 分心 {self.fmt_hm(s['by_category']['distraction'])} · 📦 其他 {self.fmt_hm(s['by_category']['other'])}",
            "",
            "## 📅 每日总时长",
            "| 日期 | 星期 | 总时长 | 分心时长 |",
            "|---|---|---|---|",
        ]
        for d in s["daily"]:
            tot_s = self.fmt_hm(d["total_minutes"]) if d["total_minutes"] > 0 else "—"
            dist_s = self.fmt_hm(d["distraction_minutes"]) if d["distraction_minutes"] > 0 else "—"
            lines.append(f"| {d['date']} | {d['weekday']} | {tot_s} | {dist_s} |")

        lines.extend(["", "## 🏆 Top 5 App"])
        if s["top_apps"]:
            for i, app in enumerate(s["top_apps"], 1):
                label = CATEGORY_LABELS.get(app["category"], app["category"])
                lines.append(f"{i}. **{app['name']}** (`{app['package']}`) — {self.fmt_hm(app['minutes'])} [{label}]")
        else:
            lines.append("- 本周暂无上报数据")

        if s["unmapped_apps"]:
            lines.extend(["", "## 📦 未分类包名（可补充到 `app_categories.json`）"])
            for u in s["unmapped_apps"]:
                lines.append(f"- `{u['package']}`（{u['name']}，{self.fmt_hm(u['minutes'])}）")

        if ai_comment:
            lines.extend(["", "## 💡 本周简评", ai_comment.strip()])

        lines.append("")
        return filename, "\n".join(lines)
