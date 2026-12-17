import os
import re
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# API Keys
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
JINA_API_KEY = os.getenv("JINA_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

# Paths (defensive normalization for Windows/Linux/Cloud compatibility)
raw_base_path = os.getenv("OBSIDIAN_BASE_PATH", r"G:\我的云端硬盘\Obsidian\Knowledge Base").strip()
path_parts = [p.strip() for p in re.split(r'[/\\]', raw_base_path) if p.strip()]
if os.name == 'nt' and len(path_parts) > 0 and ':' in path_parts[0]:
    drive = path_parts[0]
    OBSIDIAN_BASE_PATH = drive + "\\" + "\\".join(path_parts[1:])
else:
    OBSIDIAN_BASE_PATH = ("/" if raw_base_path.startswith("/") else "") + "/".join(path_parts)
INBOX_DIR = os.path.join(OBSIDIAN_BASE_PATH, "00 Inbox (收件箱)")
SKILLS_DIR = os.path.join(OBSIDIAN_BASE_PATH, "05 技能库")
PROJECTS_DIR = os.path.join(OBSIDIAN_BASE_PATH, "02 项目库_Projects")
IDEAS_DIR = os.path.join(OBSIDIAN_BASE_PATH, "01 灵感库_Ideas")
ANKI_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "Anki卡包")
INSIGHTS_DIR = os.path.join(OBSIDIAN_BASE_PATH, "07 洞见库_Insights")
ARCHIVES_DIR = os.path.join(OBSIDIAN_BASE_PATH, "06 归档库_Archives")
OPEN_QUESTIONS_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "开放性思考")
WEEKLY_ROLLUP_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每周复盘")
LAAP_FEEDBACK_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "数字生命体反馈")
LAAP_IDENTITY_FILE = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "数字生命体人设.md")
DAILY_BRIEFING_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每日简报")
RSS_FEEDS_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "RSS Feed")
ASSET_RADAR_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "资产雷达")
POLAR_STAR_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "北极星看板")
SKILL_COMPOUNDING_DIR = os.path.join(POLAR_STAR_DIR, "技能复利记录")


# ---------------------------------------------------------------------------
# v2 Pipeline Feature Flags & Cadence Switches (flip back to v1 values to rollback)
# ---------------------------------------------------------------------------
def env_bool(name: str, default: bool) -> bool:
    """Parse boolean env flag ('1'/'true'/'yes' -> True)."""
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return val.strip().lower() in ("1", "true", "yes")


def env_int(name: str, default: int, minimum: int = 1) -> int:
    """Parse positive integer env config with safe fallback."""
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    try:
        parsed = int(val.strip())
        return max(minimum, parsed)
    except ValueError:
        return default


HARD_MAX_DAILY_REVIEWS = 1


def clamp_max_daily_reviews(raw_val: int) -> int:
    """Hard-clamp daily review cap to [1, HARD_MAX_DAILY_REVIEWS] so misconfigured env never floods."""
    return min(HARD_MAX_DAILY_REVIEWS, max(1, int(raw_val)))


def get_pipeline_config() -> dict:
    """Read current v2 pipeline switches from environment (supports runtime override in tests)."""
    return {
        "enable_idea_to_project": env_bool("ENABLE_IDEA_TO_PROJECT", True),
        "idea_to_project_interval_days": env_int("IDEA_TO_PROJECT_INTERVAL_DAYS", 7),
        "enable_anki": env_bool("ENABLE_ANKI", False),
        "enable_weekly_digest": env_bool("ENABLE_WEEKLY_DIGEST", True),
        "enable_project_explorer": env_bool("ENABLE_PROJECT_EXPLORER", False),
        "enable_laap": env_bool("ENABLE_LAAP", False),
        "enable_asset_radar": env_bool("ENABLE_ASSET_RADAR", False),
        "skill_merger_interval_days": env_int("SKILL_MERGER_INTERVAL_DAYS", 14),
        "auto_linker_interval_days": env_int("AUTO_LINKER_INTERVAL_DAYS", 7),
        "polar_star_interval_days": env_int("POLAR_STAR_INTERVAL_DAYS", 7),
        "max_daily_reviews": clamp_max_daily_reviews(env_int("MAX_DAILY_REVIEWS", 1)),
    }


def _resolve_git_commit() -> str:
    import subprocess
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _resolve_bot_username(resolve_remote: bool = True) -> str:
    env_name = (os.getenv("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@")
    if env_name:
        return env_name
    if not resolve_remote or os.getenv("PYTEST_CURRENT_TEST"):
        return "unknown"
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        return "unconfigured"
    try:
        import requests
        resp = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            uname = ((data.get("result") or {}).get("username") or "").strip()
            if uname:
                return uname
    except Exception:
        pass
    return "unknown"


def get_startup_config_summary(resolve_bot_username: bool = True) -> dict:
    """Return startup diagnostic config summary for logging."""
    raw_reviews = env_int("MAX_DAILY_REVIEWS", 1)
    effective_reviews = clamp_max_daily_reviews(raw_reviews)
    return {
        "bot_username": _resolve_bot_username(resolve_remote=resolve_bot_username),
        "max_daily_reviews": effective_reviews,
        "raw_max_daily_reviews": raw_reviews,
        "push_new_card_auto": env_bool("PUSH_NEW_CARD_AUTO", False),
        "git_commit": _resolve_git_commit(),
    }


def format_startup_config_summary(resolve_bot_username: bool = True) -> str:
    s = get_startup_config_summary(resolve_bot_username=resolve_bot_username)
    cap_desc = (
        f"{s['max_daily_reviews']} (env={s['raw_max_daily_reviews']} clamped)"
        if s["raw_max_daily_reviews"] != s["max_daily_reviews"]
        else str(s["max_daily_reviews"])
    )
    return (
        f"🚀 Startup config | bot=@{s['bot_username']} | "
        f"MAX_DAILY_REVIEWS={cap_desc} | "
        f"PUSH_NEW_CARD_AUTO={s['push_new_card_auto']} | "
        f"commit={s['git_commit']}"
    )


ENABLE_IDEA_TO_PROJECT = env_bool("ENABLE_IDEA_TO_PROJECT", True)
ENABLE_ANKI = env_bool("ENABLE_ANKI", False)
ENABLE_WEEKLY_DIGEST = env_bool("ENABLE_WEEKLY_DIGEST", True)
ENABLE_PROJECT_EXPLORER = env_bool("ENABLE_PROJECT_EXPLORER", False)
ENABLE_LAAP = env_bool("ENABLE_LAAP", False)
ENABLE_ASSET_RADAR = env_bool("ENABLE_ASSET_RADAR", False)
SKILL_MERGER_INTERVAL_DAYS = env_int("SKILL_MERGER_INTERVAL_DAYS", 14)
AUTO_LINKER_INTERVAL_DAYS = env_int("AUTO_LINKER_INTERVAL_DAYS", 7)
POLAR_STAR_INTERVAL_DAYS = env_int("POLAR_STAR_INTERVAL_DAYS", 7)
MAX_DAILY_REVIEWS = clamp_max_daily_reviews(env_int("MAX_DAILY_REVIEWS", 1))
