import functools
import hmac
import os
import re
import sys
import tempfile
import time
import shutil
import subprocess
import logging
import datetime
import threading
import urllib.request
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from uuid import uuid4
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from google import genai
from google.genai import types
import asyncio

_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_BOT_DIR, ".."))
if _BOT_DIR not in sys.path:
    sys.path.insert(0, _BOT_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from habit_store import (
    HABITS_CONFIG,
    HABIT_NAME_BY_ID,
    HabitStore,
    SG_TZ,
    format_weekly_laap_line,
    normalize_habit_id,
    now_sg,
    today_sg_str,
)
from shift_schedule import (
    SHIFT_LABELS,
    SHIFT_MODE_LABELS,
    VALID_SHIFT_MODES,
    VALID_SHIFTS,
    build_daily_card_text,
    get_base_push_times,
    get_fixed_push_time,
    get_next_push_info,
    get_push_time_str,
    load_mainline,
    load_shift_config,
    resolve_shift_for_date,
    save_mainline,
    should_send_daily_push,
    touch_mainline,
)
from screentime_store import CATEGORY_LABELS, ScreenTimeStore
from feed_sampler import FeedSampleStore
from mainline_mailer import (
    format_mainline_email_reply_suffix,
    send_mainline_update_email,
)
from reading_thoughts import (
    READING_CARD_MIN_THOUGHTS,
    ReadingThoughtStore,
    format_ingest_reply,
    format_weekly_review_line,
    get_reading_card_path,
    get_reading_card_rel_path,
    is_weread_export,
    parse_single_text_thought,
    parse_single_voice_thought,
)
from src.telegram_notify import normalize_source_url
from src.url_card_service import RESULT_MARKER as URL_CARD_RESULT_MARKER
from src.url_card_service import extract_url_from_message

# Load environment variables
load_dotenv()

# Inject rclone root folder ID to completely bypass path resolution bugs
_obsidian_folder_id = os.getenv("OBSIDIAN_FOLDER_ID", "").strip()
if _obsidian_folder_id:
    os.environ["RCLONE_DRIVE_ROOT_FOLDER_ID"] = _obsidian_folder_id

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
import json
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
INBOX_DIR = os.getenv("INBOX_DIR", "").strip()
IDEAS_DIR = os.getenv("IDEAS_DIR", "").strip()
RESCUETIME_API_KEY = os.getenv("RESCUETIME_API_KEY", "").strip()

_TOKEN_REDACT_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")


def redact_sensitive_text(text: str) -> str:
    """Mask Telegram bot tokens (`bot<digits>:<token>`) in log strings."""
    return _TOKEN_REDACT_RE.sub("bot<REDACTED>", text)


class TokenRedactionFilter(logging.Filter):
    """Logging filter that redacts Telegram bot tokens from messages and format args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_sensitive_text(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_sensitive_text(a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.args, str):
                record.args = redact_sensitive_text(record.args)
        return True


# Setup logging with token redaction and quiet httpx
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
_redaction_filter = TokenRedactionFilter()
for _h in logging.getLogger().handlers:
    _h.addFilter(_redaction_filter)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
logger.addFilter(_redaction_filter)

# Verify environment
if not all([TELEGRAM_BOT_TOKEN, GEMINI_API_KEY]):
    logger.error("Missing required environment variables (TELEGRAM_BOT_TOKEN, GEMINI_API_KEY). Check .env file.")
    exit(1)

client = genai.Client(api_key=GEMINI_API_KEY)

MOUNT_POINT = "/mnt/gdrive"

def _normalize_env_path(raw: str) -> str:
    """Normalize env path: strip surrounding quotes and per-component whitespace/quotes."""
    cleaned = (raw or "").strip().strip('"').strip("'").strip()
    if not cleaned:
        return ""
    is_abs = cleaned.startswith("/") or cleaned.startswith("\\")
    parts = [p.strip().strip('"').strip("'").strip() for p in re.split(r'[/\\]', cleaned)]
    parts = [p for p in parts if p]
    return ("/" if is_abs else "") + "/".join(parts)


raw_base_path = os.getenv("OBSIDIAN_BASE_PATH", "/mnt/gdrive/Obsidian/Knowledge Base")
OBSIDIAN_BASE_PATH = _normalize_env_path(raw_base_path) or "/mnt/gdrive/Obsidian/Knowledge Base"

if not INBOX_DIR:
    INBOX_DIR = os.path.join(OBSIDIAN_BASE_PATH, "00 Inbox (收件箱)")
else:
    INBOX_DIR = _normalize_env_path(INBOX_DIR)

if not IDEAS_DIR:
    IDEAS_DIR = os.path.join(OBSIDIAN_BASE_PATH, "01 灵感库_Ideas")
else:
    IDEAS_DIR = _normalize_env_path(IDEAS_DIR)

DAILY_NOTES_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "日记")
DEBUGGER_ARCHIVE_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "认知调试记录")
COURT_ARCHIVE_DIR = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "投资建议")
CHAT_ID_FILE = os.path.join(os.path.dirname(__file__), "registered_users.json")

# Local SQLite stores for v2 habit check-ins, reading thoughts, and screen time (no rclone on hot paths)
habit_store = HabitStore()
screentime_store = ScreenTimeStore()
reading_store = ReadingThoughtStore(habit_store.db_path)
_DEFAULT_READING_STORE = reading_store


def _get_reading_store() -> ReadingThoughtStore:
    """Return active ReadingThoughtStore, respecting monkeypatches of either reading_store or habit_store."""
    if reading_store is not None and reading_store is not _DEFAULT_READING_STORE:
        return reading_store
    if reading_store is not None and reading_store.db_path == habit_store.db_path:
        return reading_store
    return ReadingThoughtStore(habit_store.db_path)


def verify_screentime_api_key(provided_key: str | None) -> bool:
    """Verify X-API-Key header against SCREENTIME_API_KEY env var (constant-time)."""
    expected = (os.getenv("SCREENTIME_API_KEY") or "").strip()
    if not expected or not provided_key:
        return False
    return hmac.compare_digest(expected, provided_key.strip())


def _env_flag(name: str, default: bool = False) -> bool:
    """Parse boolean environment flag (1/true/yes)."""
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return val.strip().lower() in ("1", "true", "yes")


def _parse_hhmm(time_str: str, fallback: tuple[int, int] = (20, 0)) -> tuple[int, int]:
    """Parse 'HH:MM' into (hour, minute) with safe fallback."""
    try:
        parts = (time_str or "").strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    return fallback


# ---------------------------------------------------------------------------
# Background HTTP Server for Mobile metrics (StayFree + MacroDroid HTTP POST)
# ---------------------------------------------------------------------------
def send_telegram_message(chat_id: int, text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = json.dumps({"chat_id": chat_id, "text": text}).encode('utf-8')
    req = urllib.request.Request(
        url, data=data, 
        headers={'Content-Type': 'application/json'},
        method='POST'
    )
    try:
        with urllib.request.urlopen(req) as response:
            logger.info("Audit telegram notification sent successfully.")
    except Exception as e:
        logger.error(f"Failed to send telegram notification: {e}")

def process_audit_and_notify(text: str):
    logger.info("Starting background audit for received UsageStats...")
    
    # 1. Ask Gemini to audit
    prompt = f"""
    You are an elite productivity and digital minimalism auditor (like Ray Dalio / Cal Newport).
    Analyze the following raw notification containing daily screen time stats for Android.
    
    Raw Data:
    {text}
    
    Tasks:
    1. Identify the total screen time.
    2. Extract key apps and their usage times.
    3. Categorize them into:
       - 🎯 Core Tasks (efficiency, learning, coding, hard skills)
       - 🛡️ Essential Life/Communication (WeChat, tools, banking, transport)
       - 📵 Distraction Noise (short videos, games, mindless feeds, social media)
    4. Calculate the S/N ratio (Signal to Noise Ratio) = Core Tasks duration / Distraction Noise duration. (If denominator is 0, write 'No Noise').
    5. Write a 2-sentence sharp, constructive CBT audit advice (in Chinese).
    6. Generate a beautiful markdown report (in Chinese).
    """
    
    try:
        # Notify immediately that processing started
        users = get_registered_users()
        for chat_id in users:
            send_telegram_message(chat_id, "📊 收到手机应用使用时长数据，正在进行注意力审计与分类...")

        response = client.models.generate_content(
            model='gemini-3.5-flash',
            contents=prompt
        )
        report_md = response.text
        
        # 2. Save via rclone
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        filepath = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "个人审计", "注意力审计", f"注意力审计_{today_str}.md")
        
        # Write to temp file and copy
        temp_path = f"/tmp/audit_{today_str}_{uuid4()}.md"
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(f"---\n创建时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n标签: #注意力审计 #数字极简\n---\n# 📊 注意力审计日报 ({today_str})\n\n" + report_md)
            
        subprocess.run(["rclone", "copyto", temp_path, mount_path_to_remote(filepath)], timeout=20)
        if os.path.exists(temp_path):
            os.remove(temp_path)
            
        logger.info(f"Attention audit report saved to GDrive: {filepath}")
        
        # 3. Notify users via TG
        if users:
            tg_text = f"✅ **今日注意力审计已完成！**\n\n报告已同步至 Obsidian：\n`注意力审计_{today_str}.md`"
            for chat_id in users:
                send_telegram_message(chat_id, tg_text)
                
    except Exception as e:
        logger.error(f"Failed background audit: {e}")
        users = get_registered_users()
        for chat_id in users:
            send_telegram_message(chat_id, f"❌ 注意力审计失败: {e}")

def _check_and_alert_distraction_streak(date_str: str) -> None:
    """Optional alert: only fires when distraction > SCREENTIME_DISTRACTION_LIMIT_MIN for 3 consecutive days."""
    try:
        limit = float((os.getenv("SCREENTIME_DISTRACTION_LIMIT_MIN") or "0").strip() or "0")
        if limit <= 0:
            return
        ref = datetime.date.fromisoformat(date_str)
        triggered, daily = screentime_store.check_distraction_streak(ref, limit_minutes=limit, streak_days=3)
        if triggered:
            detail = " / ".join(f"{d[5:]} {int(round(m))}m" for d, m in daily)
            msg = f"⚠️ 分心类屏幕时间已连续 3 天超过 {int(limit)} 分钟（{detail}）。"
            for chat_id in get_registered_users():
                send_telegram_message(chat_id, msg)
    except Exception as e:
        logger.error(f"Distraction streak alert check failed: {e}")


class UsageStatsHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Clean console output
        logger.info("%s - - [%s] %s" % (self.address_string(), self.log_date_time_string(), format%args))

    def _send_json(self, status_code: int, payload: dict):
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode('utf-8'))

    def do_POST(self):
        # Require X-API-Key authentication on all telemetry endpoints
        api_key = self.headers.get("X-API-Key")
        if not verify_screentime_api_key(api_key):
            self._send_json(401, {"error": "unauthorized"})
            return

        if self.path == "/screentime":
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                post_data = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(post_data)

                if isinstance(data, dict) and isinstance(data.get("days"), list):
                    day_results = [screentime_store.upsert_daily_usage(d) for d in data["days"]]
                    dates = sorted(r["date"] for r in day_results if r.get("date"))
                    date_range = f"{dates[0]}..{dates[-1]}" if len(dates) > 1 else (dates[0] if dates else "none")
                    total_apps = sum(int(r.get("apps_saved", 0)) for r in day_results)
                    logger.info(
                        "[screentime] received_at=%s date_range=%s days=%d count=%d",
                        now_sg().strftime("%Y-%m-%d %H:%M:%S%z"),
                        date_range,
                        len(day_results),
                        total_apps,
                    )
                    self._send_json(200, {"status": "ok", "days_saved": len(day_results), "apps_saved": total_apps, "results": day_results})
                    if dates:
                        threading.Thread(
                            target=_check_and_alert_distraction_streak,
                            args=(dates[-1],),
                            daemon=True,
                        ).start()
                else:
                    result = screentime_store.upsert_daily_usage(data)
                    logger.info(
                        "[screentime] received_at=%s date_range=%s days=1 count=%d",
                        now_sg().strftime("%Y-%m-%d %H:%M:%S%z"),
                        result["date"],
                        int(result.get("apps_saved", 0)),
                    )
                    self._send_json(200, {"status": "ok", **result})
                    threading.Thread(
                        target=_check_and_alert_distraction_streak,
                        args=(result["date"],),
                        daemon=True,
                    ).start()
            except ValueError as ve:
                self._send_json(400, {"error": str(ve)})
            except Exception as e:
                logger.error(f"Error in /screentime handler: {e}")
                self._send_json(500, {"error": "internal_error"})
        elif self.path == "/usagestats":
            # Legacy StayFree/MacroDroid endpoint (kept for compatibility, auth-protected)
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                post_data = self.rfile.read(content_length).decode('utf-8')
                data = json.loads(post_data)
                text = data.get("text", "")
                self._send_json(200, {"status": "received"})
                threading.Thread(target=process_audit_and_notify, args=(text,), daemon=True).start()
            except Exception as e:
                logger.error(f"Error in web server POST handler: {e}")
                self._send_json(400, {"error": "bad_request"})
        else:
            self._send_json(404, {"error": "not_found"})


def get_rclone_remote():
    """Detect the configured rclone remote name (e.g. 'gdrive:')."""
    try:
        result = subprocess.run(["rclone", "listremotes"], capture_output=True, text=True, timeout=10)
        remotes = [r.strip() for r in result.stdout.strip().split('\n') if r.strip()]
        if remotes:
            logger.info(f"Detected rclone remote: {remotes[0]}")
            return remotes[0]
    except Exception as e:
        logger.warning(f"Could not detect rclone remote: {e}")
    return None


RCLONE_REMOTE = get_rclone_remote()


def mount_path_to_remote(mount_path):
    """Convert a local mount path to an rclone remote path."""
    rel = os.path.relpath(mount_path, MOUNT_POINT)
    folder_id = os.getenv("OBSIDIAN_FOLDER_ID", "").strip()
    if folder_id and (rel.startswith("Obsidian/") or rel.startswith("Obsidian\\")):
        rel = rel[9:]
    rel = rel.replace('\\', '/')
    remote_prefix = RCLONE_REMOTE if RCLONE_REMOTE else "gdrive:"
    if not remote_prefix.endswith(":"):
        remote_prefix += ":"
    return f"{remote_prefix}{rel}"


def rclone_append(filepath, content):
    """Append content to a Google Drive file using rclone CLI (no FUSE conflicts)."""
    remote = mount_path_to_remote(filepath)
    logger.info(f"rclone_append to: {remote}")
    
    # Step 1: Read the latest version directly from Google Drive
    result = subprocess.run(
        ["rclone", "cat", remote],
        capture_output=True, timeout=30
    )
    existing = result.stdout.decode("utf-8") if result.returncode == 0 else ""
    
    # Step 2: Append new content
    updated = existing + content
    
    # Step 3: Upload back atomically via rclone rcat
    proc = subprocess.run(
        ["rclone", "rcat", remote],
        input=updated.encode("utf-8"), timeout=30
    )
    if proc.returncode == 0:
        logger.info("rclone_append succeeded.")
    else:
        logger.error(f"rclone_append failed: {proc.stderr}")
    return proc.returncode == 0


def rclone_write_new(local_path, dest_path):
    """Upload a new local file to Google Drive using rclone CLI (primary) with FUSE fallback.
    Uses rclone copyto / rcat directly to Google Drive to ensure cloud sync,
    and also updates FUSE cache if available.
    """
    success = False
    remote = mount_path_to_remote(dest_path)
    logger.info(f"Writing new file via rclone to: {remote}")
    
    # 1. Primary: rclone copyto directly to remote Google Drive
    try:
        proc = subprocess.run(["rclone", "copyto", local_path, remote], capture_output=True, text=True, timeout=30)
        if proc.returncode == 0:
            logger.info(f"rclone copyto succeeded: {remote}")
            success = True
        else:
            logger.warning(f"rclone copyto failed (code {proc.returncode}): {proc.stderr.strip()}. Attempting rclone rcat...")
            with open(local_path, "rb") as f:
                content_bytes = f.read()
            proc2 = subprocess.run(["rclone", "rcat", remote], input=content_bytes, capture_output=True, timeout=30)
            if proc2.returncode == 0:
                logger.info(f"rclone rcat succeeded: {remote}")
                success = True
            else:
                logger.error(f"rclone rcat failed: {proc2.stderr.strip()}")
    except Exception as e:
        logger.error(f"rclone CLI upload exception: {e}")

    # 2. Secondary: Update local FUSE mount if present and writable (use copyfile, not copy2, to avoid copystat failure)
    try:
        if os.path.exists(MOUNT_POINT):
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            shutil.copyfile(local_path, dest_path)
            logger.info(f"FUSE local copyfile succeeded: {dest_path}")
            success = True
    except Exception as e:
        logger.debug(f"FUSE copyfile fallback note: {e}")

    return success


# ---------------------------------------------------------------------------
# Strict Chat Whitelist (P0 Security: only TELEGRAM_CHAT_ID from .env allowed)
# ---------------------------------------------------------------------------
def get_allowed_chat_ids() -> set[int]:
    """Return whitelisted chat IDs strictly from .env TELEGRAM_CHAT_ID (supports comma-separated)."""
    raw = (os.getenv("TELEGRAM_CHAT_ID") or "").strip().strip('"').strip("'")
    allowed: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            allowed.add(int(cleaned))
        except ValueError:
            logger.warning("Ignoring invalid non-integer entry in TELEGRAM_CHAT_ID.")
    return allowed


def is_authorized_chat(chat_id: int | None) -> bool:
    if chat_id is None:
        return False
    return chat_id in get_allowed_chat_ids()


def require_authorized(func):
    """Decorator enforcing strict TELEGRAM_CHAT_ID whitelist on all bot handlers."""

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        chat_id = update.effective_chat.id if update and update.effective_chat else None
        if not is_authorized_chat(chat_id):
            logger.warning(f"Rejected unauthorized access from chat_id={chat_id}")
            if update and update.callback_query:
                try:
                    await update.callback_query.answer("⛔ 未经授权", show_alert=True)
                except Exception:
                    pass
            elif update and update.effective_message:
                try:
                    await update.effective_message.reply_text("⛔ 未经授权的访问。")
                except Exception:
                    pass
            return None
        return await func(update, context, *args, **kwargs)

    return wrapper


def register_user(chat_id: int):
    """DEPRECATED (P0 Security): automatic user registration is disabled."""
    return


def get_registered_users() -> list[int]:
    """Return authorized push target chat IDs strictly from TELEGRAM_CHAT_ID whitelist."""
    return sorted(get_allowed_chat_ids())

# ---------------------------------------------------------------------------
# Daily Note & Habit Check-in Logic (Syncs via rclone)
# ---------------------------------------------------------------------------
def get_daily_note_content(date_str: str) -> tuple[str, bool]:
    """DEPRECATED in v2: habit check-ins now use local SQLite (habit_store.py).

    Reads daily note content from Google Drive, or returns a minimal template if missing.
    """
    filepath = os.path.join(DAILY_NOTES_DIR, f"{date_str}.md")
    remote = mount_path_to_remote(filepath)
    
    logger.info(f"Reading daily note: {remote}")
    result = subprocess.run(["rclone", "cat", remote], capture_output=True, timeout=20)
    if result.returncode == 0:
        return result.stdout.decode("utf-8"), True
    else:
        # Minimal v2 template (removed 3 reflection questions)
        template = f"""---
创建时间: {date_str} 20:00
标签: #日记 #个人审计
---
# {date_str} 日记

## ⚡ 今日微习惯
"""
        for h in HABITS_CONFIG:
            template += f"- [ ] {h['name']}\n"
            
        template += "\n## ✍️ 今日记录（可选）\n- \n"
        return template, False

def write_daily_note(date_str: str, content: str):
    """DEPRECATED in v2: Saves updated daily note content back to Google Drive."""
    filepath = os.path.join(DAILY_NOTES_DIR, f"{date_str}.md")
    remote = mount_path_to_remote(filepath)
    
    # Write to a temp local file first
    temp_path = os.path.join(tempfile.gettempdir(), f"daily_{date_str}_{uuid4()}.md")
    with open(temp_path, "w", encoding="utf-8") as f:
        f.write(content)
        
    logger.info(f"Uploading daily note update: {remote}")
    subprocess.run(["rclone", "copyto", temp_path, remote], timeout=20)
    
    if os.path.exists(temp_path):
        os.remove(temp_path)

def check_habit_checked_local(date_str: str, habit_name: str, existing_files: set) -> tuple[bool, bool]:
    """Helper to check if a habit is checked off in a specific daily note."""
    filename = f"{date_str}.md"
    if filename not in existing_files:
        return False, False
        
    filepath = os.path.join(DAILY_NOTES_DIR, filename)
    try:
        # Note: Since FUSE might download the file when opening, we read it locally
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
        pattern = rf"- \[x\]\s*{re.escape(habit_name)}"
        if re.search(pattern, content, re.IGNORECASE):
            return True, True
        return True, False
    except Exception as e:
        logger.debug(f"Failed to read local note {filename} for streak: {e}")
        return False, False

def calculate_habit_streak(habit_name: str) -> int:
    """DEPRECATED in v2: Calculates the current continuous streak from local FUSE daily notes."""
    today = datetime.date.today()
    streak = 0
    
    # List files once to avoid repeated disk checks
    existing_files = set()
    if os.path.exists(DAILY_NOTES_DIR):
        try:
            existing_files = set(os.listdir(DAILY_NOTES_DIR))
        except Exception as e:
            logger.warning(f"Failed to list daily notes directory: {e}")
            
    for day_offset in range(30):
        check_date = today - datetime.timedelta(days=day_offset)
        date_str = check_date.strftime("%Y-%m-%d")
        
        exists, checked = check_habit_checked_local(date_str, habit_name, existing_files)
        
        if day_offset == 0:
            # If checking today, and it exists and is checked, count it.
            # If not checked or not existing today, we don't break the streak yet,
            # we just check starting from yesterday.
            if exists and checked:
                streak += 1
            continue
            
        if exists and checked:
            streak += 1
        else:
            # Streak broken!
            break
            
    return streak


def classify_and_save(content: str):
    """Uses Gemini to classify content into an inbox category or Idea, and writes it."""
    prompt = f"""你是一个智能分类助手。请根据用户输入，将其分类，并以 JSON 格式返回。

分类选项 (category 字段):
- "AI.md": 关于人工智能、大模型、AI工具的内容
- "财商知识.md": 关于投资、理财、商业、经济的内容
- "IDEA": 灵感、点子、创业想法、可以执行或者孵化的构想
- "认知提升.md": 个人成长、思维模型、心理学、其他无法分类的通用内容（不算是具体的IDEA的话）

如果 category 是 "IDEA"，你还必须根据以下字段提供结构化内容（否则可以为空）：
- "idea_title": 给这个灵感起个简短的名字 (核心词+场景)
- "idea_type": 从中选一个 ["🛠️ 自动化/代码构想 (提升效率)", "💼 职场/硬技能开发 (职业发展)", "💰 财富/资源优化 (资产配置)", "🤔 纯粹的奇思妙想 (生活感悟)"]
- "idea_feasibility": 从中选一个 ["⭐⭐⭐ 极高 (这周末就能搞定)", "⭐⭐ 中等 (需要查资料/花几天时间)", "⭐ 较低 (先存着，以后再说)"]
- "idea_summary": 用一句话概括这个灵感
- "idea_why": 它能解决什么痛点？或者能带来什么好处？(一段话)
- "idea_next_step": 如果要把这个灵感变成现实，我的第一个微小动作是什么？(一句话)

用户输入内容:
{content}
"""
    try:
        response = client.models.generate_content(
            model='gemini-3.5-flash',
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.2,
                response_mime_type="application/json"
            )
        )
        
        raw_text = response.text
        if raw_text.startswith("```json"):
            raw_text = raw_text[7:]
        if raw_text.endswith("```"):
            raw_text = raw_text[:-3]
            
        data = json.loads(raw_text.strip())
        category = data.get("category", "认知提升.md")
        
        if category == "IDEA" and IDEAS_DIR:
            import re
            raw_title = data.get("idea_title", "未命名灵感")
            title = re.sub(r'[\\/:*?"<>|]', '_', raw_title).strip()
            clean_title = re.sub(r'^[💡\s]+', '', title)
            current_time = time.strftime("%Y-%m-%d %H:%M")
            idea_type = data.get("idea_type", "🤔 纯粹的奇思妙想 (生活感悟)")
            idea_feasibility = data.get("idea_feasibility", "⭐⭐ 中等 (需要查资料/花几天时间)")
            idea_summary = data.get("idea_summary", content)
            idea_why = data.get("idea_why", "")
            idea_next_step = data.get("idea_next_step", "")
            
            md_content = f"""---
创建时间: {current_time}
灵感分类: {idea_type}
落地可行性: {idea_feasibility}
---
# 💡 {clean_title}

## 💭 这是个什么点子？(The Idea)
> **一句话简述：** {idea_summary}

## 🔗 为什么觉得它有用？(The Why)
> **它能解决什么痛点？或者能带来什么好处？**
- {idea_why}

## 👣 下一步行动 (Next Step)
> **如果要把这个灵感变成现实，我的第一个微小动作是什么？**
- [ ] {idea_next_step}
"""
            filename = f"💡 {clean_title}.md"
            temp_path = f"/tmp/{uuid4()}_{clean_title}.md"
            final_path = os.path.join(IDEAS_DIR, filename)
            
            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(md_content)
            write_ok = rclone_write_new(temp_path, final_path)
            if os.path.exists(temp_path):
                os.remove(temp_path)
                
            if not write_ok:
                logger.error(f"Failed to write idea file to: {final_path}")
                return None
                
            logger.info(f"Saved idea to: {final_path}")
            return "灵感库_Ideas"
            
        else:
            if category not in ["AI.md", "财商知识.md", "认知提升.md"]:
                category = "认知提升.md"
                
            logger.info(f"Classified as: {category}")
            filepath = os.path.join(INBOX_DIR, category)
            
            safe_content = content.replace('\n', ' ')
            current_time = time.strftime("%Y-%m-%d %H:%M")
            task_entry = f"- [ ] #待处理 {current_time} | {safe_content}\n"
            
            append_ok = rclone_append(filepath, task_entry)
            if not append_ok:
                logger.error(f"Failed to append to: {filepath}")
                return None
            return category
    except Exception as e:
        logger.error(f"Failed to classify and save: {e}")
        raise e

def upload_and_process_with_gemini(file_path: str, prompt: str) -> str:
    """Uploads a local file to Gemini and prompts it."""
    logger.info(f"Uploading {file_path} to Gemini...")
    gemini_file = client.files.upload(file=file_path)
    
    try:
        while gemini_file.state.name == "PROCESSING":
            logger.info("Waiting for file to be processed by Gemini...")
            time.sleep(3)
            gemini_file = client.files.get(name=gemini_file.name)
            
        if gemini_file.state.name == "FAILED":
            raise Exception("File processing failed on Gemini servers.")
            
        logger.info("Generating content...")
        response = client.models.generate_content(
            model='gemini-3.5-flash',
            contents=[gemini_file, prompt]
        )
        return response.text
    finally:
        logger.info(f"Deleting file {gemini_file.name} from Gemini...")
        client.files.delete(name=gemini_file.name)


@require_authorized
async def debug_paths(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Debug command to list exact Google Drive folder names."""
    try:
        await update.message.reply_text("正在查询 Google Drive 根目录的文件夹确切名称 (带引号，以检查空格)...")
        result = subprocess.run(["rclone", "lsf", f"{RCLONE_REMOTE}"], capture_output=True, text=True, timeout=20)
        lines = result.stdout.split("\n")
        obsidian_dirs = [f"'{line}'" for line in lines if "bsidian" in line.lower()]
        
        if not obsidian_dirs:
            await update.message.reply_text("未在根目录找到任何包含 Obsidian 的文件夹。")
        else:
            await update.message.reply_text(f"找到以下匹配的文件夹:\n" + "\n".join(obsidian_dirs))
    except Exception as e:
        await update.message.reply_text(f"查询失败: {e}")

@require_authorized
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a message when the command /start is issued."""
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        f"你好！我是你的 Obsidian Inbox 助理。\n\n"
        f"⚡ **微习惯系统已激活（v2 精简版）**\n"
        f"ℹ️ **你的 Chat ID**：`{chat_id}`\n\n"
        f"每天按你的班次推一次，发送 /today 可随时查看和打卡。\n"
        f"常用命令：/today 今日卡片 · /shift 覆盖今日班次 · /shiftmode 切换班制 · /habits 今日状态 · /week 本周统计。\n\n"
        f"发送文字、链接、语音或文档，我会自动帮你分类并写入到 Inbox 中。",
        parse_mode="Markdown"
    )


@require_authorized
async def handle_usage_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text
    logger.info("Received UsageStats report.")
    
    await update.message.reply_text("📊 收到应用使用时长数据，正在进行注意力审计与分类...")
    
    # 1. Ask Gemini to audit
    prompt = f"""
    You are an elite productivity and digital minimalism auditor (like Ray Dalio / Cal Newport).
    Analyze the following raw notification containing daily screen time stats for Android.
    
    Raw Data:
    {text}
    
    Tasks:
    1. Identify the total screen time.
    2. Extract key apps and their usage times.
    3. Categorize them into:
       - 🎯 Core Tasks (efficiency, learning, coding, hard skills)
       - 🛡️ Essential Life/Communication (WeChat, tools, banking, transport)
       - 📵 Distraction Noise (short videos, games, mindless feeds, social media)
    4. Calculate the S/N ratio (Signal to Noise Ratio) = Core Tasks duration / Distraction Noise duration. (If denominator is 0, write 'No Noise').
    5. Write a 2-sentence sharp, constructive CBT audit advice (in Chinese).
    6. Generate a beautiful markdown report (in Chinese).
    """
    
    try:
        response = await asyncio.to_thread(
            client.models.generate_content,
            model='gemini-3.5-flash',
            contents=prompt
        )
        report_md = response.text
        
        # 2. Save via rclone
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        filepath = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "个人审计", "注意力审计", f"注意力审计_{today_str}.md")
        
        # Write to temp file and copy
        temp_path = f"/tmp/audit_{today_str}_{uuid4()}.md"
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(f"---\n创建时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n标签: #注意力审计 #数字极简\n---\n# 📊 注意力审计日报 ({today_str})\n\n" + report_md)
            
        subprocess.run(["rclone", "copyto", temp_path, mount_path_to_remote(filepath)], timeout=20)
        if os.path.exists(temp_path):
            os.remove(temp_path)
            
        await update.message.reply_text(f"✅ 注意力审计已完成并保存至 Obsidian:\n`注意力审计_{today_str}.md`")
    except Exception as e:
        logger.error(f"Failed to audit usage stats: {e}")
        await update.message.reply_text(f"❌ 注意力审计失败: {e}")


@require_authorized
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles standard text messages or links."""
    text = update.message.text
    logger.info(f"Received text message (len={len(text)})")
    
    if text.startswith("[UsageStats]"):
        await handle_usage_stats(update, context)
        return

    if context.user_data.pop("editing_mainline", False):
        saved, mail_res = await _update_mainline_and_notify(text)
        updated_date = saved["updated_at"][:10]
        mail_suffix = format_mainline_email_reply_suffix(mail_res)
        await update.message.reply_text(
            f"✅ 主线已更新为：{saved['title']}"
            + (f"\n🔗 {saved['url']}" if saved.get("url") else "")
            + f"\n🕒 更新日期：{updated_date}"
            + mail_suffix,
            disable_web_page_preview=True,
        )
        return
        
    chat_id = update.effective_chat.id if update.effective_chat else 0
    if _is_quiz_inflight(chat_id):
        await update.message.reply_text("⏳ 正在为你出题，请等题目出来后再回答哦。")
        return

    oq_pick = await _get_active_answering_oq(chat_id, context)
    if oq_pick:
        await update.message.reply_text("⏳ 正在将您的回答归档到知识库...")
        try:
            from open_questions import save_answer
            success = await asyncio.to_thread(save_answer, oq_pick, text, habit_store)
            if success:
                await update.message.reply_text("✅ 回答已记录，该笔记状态已更新为「已回答」。")
                _clear_active_answering_oq(chat_id, context)
            else:
                await update.message.reply_text("❌ 保存失败，请查看服务器日志。")
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Error saving open question answer: {e}")
            await update.message.reply_text(f"❌ 发生错误：{e}")
        return

    # Reading thoughts ingestion (WeChat Read export or '想法：' single thought) - bypasses classify_and_save
    if is_weread_export(text):
        st = _get_reading_store()
        res = await asyncio.to_thread(st.ingest_weread_export, text, now_sg())
        reply_text, ready = format_ingest_reply(res["book"], res["added"], res["total"])
        markup = build_reading_card_prompt_markup(res["book_id"]) if ready else None
        await update.message.reply_text(reply_text, reply_markup=markup)
        return

    single_thought = parse_single_text_thought(text)
    if single_thought is not None:
        st = _get_reading_store()
        res = await asyncio.to_thread(st.ingest_single_thought, single_thought, now=now_sg())
        reply_text, ready = format_ingest_reply(res["book"], res["added"], res["total"])
        markup = build_reading_card_prompt_markup(res["book_id"]) if ready else None
        await update.message.reply_text(reply_text, reply_markup=markup)
        return

    extracted_url = extract_url_from_message(text)
    if extracted_url:
        existing = await asyncio.to_thread(_lookup_pushed_card_by_url, extracted_url)
        if existing:
            existing_title = (existing.get("title") or "").strip() or "已有卡片"
            await update.message.reply_text(f"这张卡出过了：《{existing_title}》")
            return

        await update.message.reply_text("⏳ 正在做卡片…")
        err_reason = ""
        try:
            card_res = await asyncio.wait_for(
                asyncio.to_thread(_generate_and_push_url_card, extracted_url, chat_id, text),
                timeout=180.0,
            )
            status = (card_res or {}).get("status")
            if status == "duplicate":
                dup_title = (card_res.get("title") or "").strip() or "已有卡片"
                await update.message.reply_text(f"这张卡出过了：《{dup_title}》")
                return
            if status == "queued_local":
                await update.message.reply_text("📥 抖音链接已入队，本地浏览器将自动抓取制卡。")
                return
            if status == "queued_offline":
                await update.message.reply_text("X7d 不在线，已排队")
                return
            if status == "pushed":
                return
            if status == "pushed_fallback":
                # Title-only fallback card already pushed; also preserve classification archive best-effort
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(classify_and_save, text),
                        timeout=60.0,
                    )
                except Exception as arch_err:
                    logger.warning(f"Best-effort classify_and_save after Douyin fallback card failed: {arch_err}")
                return
            err_reason = str((card_res or {}).get("error") or "未知错误").strip()
        except asyncio.TimeoutError:
            logger.error(f"Direct URL card generation timed out after 180s: {extracted_url}")
            err_reason = "处理超时（超过180秒）"
        except Exception as e:
            logger.error(f"Direct URL card generation failed for {extracted_url}: {e}")
            err_reason = str(e).strip() or e.__class__.__name__

        if len(err_reason) > 120:
            err_reason = err_reason[:119] + "…"

        # Fallback: classify_and_save so the material is never swallowed
        try:
            fallback_cat = await asyncio.wait_for(
                asyncio.to_thread(classify_and_save, text),
                timeout=60.0,
            )
            if fallback_cat:
                await update.message.reply_text(
                    f"⚠️ 制卡失败（{err_reason}），已回退分类入库到 [{fallback_cat}]"
                )
            else:
                await update.message.reply_text(
                    f"⚠️ 制卡失败（{err_reason}），回退分类入库失败，请检查服务器日志。"
                )
        except Exception as fb_err:
            logger.error(f"Fallback classify_and_save failed after card error: {fb_err}")
            await update.message.reply_text(
                f"⚠️ 制卡失败（{err_reason}），回退分类入库也失败：{fb_err}"
            )
        return
        
    await update.message.reply_text("⏳ 正在思考如何分类并写入库中...")
    try:
        # Wrap the blocking call in a wait_for to prevent infinite hanging
        category = await asyncio.wait_for(
            asyncio.to_thread(classify_and_save, text), 
            timeout=60.0
        )
        if category:
            await update.message.reply_text(f"✅ 已成功分类并记录到 [{category}]")
        else:
            await update.message.reply_text("❌ 分类或写入失败，请检查服务器日志。")
    except asyncio.TimeoutError:
        logger.error(f"classify_and_save timed out after 60s (len={len(text)})")
        await update.message.reply_text("❌ 处理超时（超过60秒），大模型API无响应，请稍后再试。")
    except Exception as e:
        logger.error(f"classify_and_save crashed: {e}")
        await update.message.reply_text(f"❌ 发生致命错误: {e}")


def build_daily_card_markup() -> InlineKeyboardMarkup:
    """Inline buttons for v2 daily habit card."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ 主线完成", callback_data="habit2:done:mainline"),
            InlineKeyboardButton("✅ 停顿完成", callback_data="habit2:done:pause"),
        ],
        [
            InlineKeyboardButton("⏭ 今天跳过", callback_data="habit2:skip_all"),
            InlineKeyboardButton("🕑 2 小时后再提醒", callback_data="habit2:snooze"),
        ],
    ])


def _render_today_card(date_str: str, include_statuses: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    cfg = load_shift_config()
    shift_type = resolve_shift_for_date(date_str, habit_store, cfg)
    mainline = load_mainline()
    statuses = habit_store.get_day_statuses(date_str) if include_statuses else None
    text = build_daily_card_text(shift_type, mainline, statuses=statuses)
    return text, build_daily_card_markup()


def _save_mainline_from_text(raw_text: str) -> dict[str, str]:
    """Parse '<title> [optional_url]' and save to mainline.json with updated_at."""
    cleaned = raw_text.strip()
    url_match = re.search(r"(https?://\S+)$", cleaned)
    if url_match:
        url = url_match.group(1).strip()
        title = cleaned[: url_match.start()].strip()
        return save_mainline(title=title, url=url, now=now_sg())
    return save_mainline(title=cleaned, url=None, now=now_sg())


async def _update_mainline_and_notify(raw_text: str) -> tuple[dict[str, str], dict]:
    """Save new mainline and send SMTP email notification (failures never affect mainline save)."""
    prev = load_mainline() or {}
    old_title = (prev.get("title") or "").strip() or "（无）"
    saved = _save_mainline_from_text(raw_text)
    try:
        mail_res = await asyncio.to_thread(
            send_mainline_update_email,
            old_title=old_title,
            new_title=saved["title"],
            url=saved.get("url", ""),
            updated_at=saved["updated_at"],
        )
    except Exception as e:
        err_type = type(e).__name__
        logger.error("Unexpected error in mainline email notification (%s).", err_type)
        mail_res = {
            "ok": False,
            "status": "failed",
            "error_type": err_type,
            "notice": f"邮件通知发送失败（{err_type}），主线已正常更新",
        }
    return saved, mail_res


@require_authorized
async def mainline_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View or update current learning mainline: /mainline [new title [url]]."""
    raw_args = " ".join(context.args).strip() if context.args else ""
    if not raw_args:
        ml = load_mainline()
        if not ml:
            await update.message.reply_text("当前未设置主线。\n用法：/mainline <当前课程标题>")
            return
        updated = (ml.get("updated_at") or "")[:10] or "未记录"
        lines = [f"🎯 当前主线：{ml.get('title') or '（无标题）'}"]
        if ml.get("url"):
            lines.append(f"🔗 链接：{ml['url']}")
        lines.append(f"🕒 更新日期：{updated}")
        lines.append("\n更新用法：/mainline <新标题>")
        await update.message.reply_text("\n".join(lines), disable_web_page_preview=True)
        return

    saved, mail_res = await _update_mainline_and_notify(raw_args)
    updated_date = saved["updated_at"][:10]
    mail_suffix = format_mainline_email_reply_suffix(mail_res)
    await update.message.reply_text(
        f"✅ 主线已更新：{saved['title']}"
        + (f"\n🔗 {saved['url']}" if saved.get("url") else "")
        + f"\n🕒 更新日期：{updated_date}"
        + mail_suffix,
        disable_web_page_preview=True,
    )


@require_authorized
async def mainline_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle weekly summary mainline buttons: mainline:keep / mainline:edit."""
    query = update.callback_query
    data = query.data or ""
    if data == "mainline:keep":
        touched = touch_mainline(now=now_sg())
        if touched:
            await query.answer(f"✅ 已确认主线没变（已刷新至 {touched['updated_at'][:10]}）")
        else:
            await query.answer("当前未设置主线，可用 /mainline <标题> 设置")
        return

    if data == "mainline:edit":
        await query.answer()
        context.user_data["editing_mainline"] = True
        await query.message.reply_text("✏️ 请直接发送新的主线标题（可附带链接，下一条消息将自动写入 mainline.json）：")
        return

    await query.answer()


@require_authorized
async def today_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manually display today's habit card without writing to push_log."""
    today_str = today_sg_str()
    text, markup = _render_today_card(today_str, include_statuses=True)
    await update.message.reply_text(text, reply_markup=markup, disable_web_page_preview=True)


@require_authorized
async def shift_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Set today's shift override: /shift early|late|rest."""
    today_str = today_sg_str()
    cfg = load_shift_config()

    if not context.args or context.args[0].strip().lower() not in VALID_SHIFTS:
        current_shift = resolve_shift_for_date(today_str, habit_store, cfg)
        push_time = get_push_time_str(current_shift, cfg, store=habit_store)
        current_label = SHIFT_LABELS.get(current_shift, current_shift)
        await update.message.reply_text(
            f"当前今日班次：{current_shift}（{current_label}，推送时间 {push_time}）\n"
            f"用法：/shift early|late|rest（仅覆盖今天，次日自动恢复）"
        )
        return

    new_shift = context.args[0].strip().lower()
    habit_store.set_shift_override(today_str, new_shift)
    new_time = get_push_time_str(new_shift, cfg, store=habit_store)

    if habit_store.has_pushed_today(today_str):
        await update.message.reply_text(
            f"✅ 今日班次已更新为 {new_shift}（{SHIFT_LABELS[new_shift]}）。今日推送已发送过，不再重复推送。"
        )
        return

    should_send, _, reason = should_send_daily_push(habit_store, now=now_sg(), config=cfg)
    if should_send:
        await update.message.reply_text(
            f"✅ 今日班次已更新为 {new_shift}（{SHIFT_LABELS[new_shift]}，目标时间 {new_time}），将在下次轮询自动推送，或直接发 /today 立即查看。"
        )
    elif reason == "window_expired":
        await update.message.reply_text(
            f"✅ 今日班次已更新为 {new_shift}（{SHIFT_LABELS[new_shift]}，目标时间 {new_time} 已超 4 小时窗口，今日不补发；可发 /today 随时打卡）。"
        )
    elif reason == "cadence_paused":
        await update.message.reply_text(
            f"✅ 今日班次已更新为 {new_shift}（{SHIFT_LABELS[new_shift]}）。当前推送处于暂停状态，发 /daily 可恢复，发 /today 可随时打卡。"
        )
    elif reason == "cadence_alternate_skip":
        await update.message.reply_text(
            f"✅ 今日班次已更新为 {new_shift}（{SHIFT_LABELS[new_shift]}）。当前为隔天推（周一/三/五），今天不自动推送；发 /daily 可恢复每天。"
        )
    else:
        await update.message.reply_text(
            f"✅ 今日班次已更新为 {new_shift}（{SHIFT_LABELS[new_shift]}），今日将于 {new_time} 推送。"
        )


def _format_next_push_line(info: dict) -> str:
    """Format human-readable next push time line from get_next_push_info()."""
    if info["status"] == "paused":
        return "下一次推送：当前已暂停（发 /daily 可恢复）"
    next_shift = info.get("next_shift") or "rest"
    label = SHIFT_LABELS.get(next_shift, next_shift)
    if info["status"] == "ready_now":
        return f"下一次推送：{info['next_date']} {info['next_time']}（{label}，将在下次轮询立即推送）"
    return f"下一次推送：{info['next_date']} {info['next_time']}（{label}）"


@require_authorized
async def shiftmode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View or switch shift mode: /shiftmode [rotating|fixed]."""
    now = now_sg()
    cfg = load_shift_config()

    if not context.args:
        info = get_next_push_info(habit_store, now=now, config=cfg)
        mode = info["mode"]
        mode_label = SHIFT_MODE_LABELS.get(mode, mode)
        fixed_time = get_fixed_push_time(cfg)
        desc = (
            "early 06:30 / late 16:00 / rest 10:00"
            if mode == "rotating"
            else f"周一至五 {fixed_time}（09:00–18:00 上班） / 周六日 rest 10:00"
        )
        lines = [
            f"当前班制：{mode}（{mode_label}）",
            f"规则：{desc}",
            _format_next_push_line(info),
        ]
        if info["cadence_mode"] == "alternate":
            lines.append("推送节奏：隔天推（周一/三/五）")
        lines.append("用法：/shiftmode rotating|fixed（法定假日可用 /shift rest 覆盖当天）")
        await update.message.reply_text("\n".join(lines))
        return

    new_mode = context.args[0].strip().lower()
    if new_mode not in VALID_SHIFT_MODES:
        await update.message.reply_text("用法：/shiftmode rotating|fixed（不带参数查看当前模式与下次推送时间）")
        return

    habit_store.set_shift_mode(new_mode, now=now)
    info = get_next_push_info(habit_store, now=now, config=cfg)
    mode_label = SHIFT_MODE_LABELS.get(new_mode, new_mode)
    next_line = _format_next_push_line(info)

    if info["today_pushed"]:
        await update.message.reply_text(
            f"✅ 班制已切换为 {new_mode}（{mode_label}）。今日推送已发送过，不再补推。\n{next_line}"
        )
        return

    if info["status"] == "paused":
        await update.message.reply_text(
            f"✅ 班制已切换为 {new_mode}（{mode_label}）。\n"
            f"当前推送仍处于暂停状态（切模式不重置暂停），发 /daily 可恢复。"
        )
        return

    cadence_note = "\n（当前仍保持隔天推：周一/三/五）" if info["cadence_mode"] == "alternate" else ""
    await update.message.reply_text(
        f"✅ 班制已切换为 {new_mode}（{mode_label}），立即生效。\n{next_line}{cadence_note}"
    )


@require_authorized
async def daily_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Restore daily habit push cadence."""
    habit_store.set_cadence_mode("daily", now=now_sg(), reduced_notice_pending=False)
    await update.message.reply_text("✅ 已恢复每天按班次推送一次。发送 /today 可随时查看今日卡片。")


@require_authorized
async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pause automatic habit pushes (/today remains available)."""
    habit_store.set_cadence_mode("paused", now=now_sg(), reduced_notice_pending=False)
    await update.message.reply_text("⏸ 已暂停习惯自动推送。随时可发 /today 手动打卡，发 /daily 恢复推送。")


@require_authorized
async def habits_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show today's habit status and weekly completion count from local SQLite (no rclone)."""
    now = now_sg()
    today_str = now.strftime("%Y-%m-%d")
    statuses = habit_store.get_day_statuses(today_str)
    stats = habit_store.get_week_stats(now.date())

    def fmt_icon(st: str | None) -> str:
        if st == "done":
            return "✅"
        if st == "skipped":
            return "⏭"
        return "⬜"

    lines = [f"⚡ 今日微习惯（{today_str}）"]
    for h in HABITS_CONFIG:
        hid = h["id"]
        lines.append(f"{fmt_icon(statuses.get(hid))} {h['name']} · 本周 {stats['done_by_habit'][hid]}/7")
    lines.append(f"\n本周完成 {stats['days_any_done']}/7 · 已响应 {stats['days_responded']}/7")

    await update.message.reply_text("\n".join(lines), reply_markup=build_daily_card_markup())


@require_authorized
async def week_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show this week's daily habit status (done/skipped/none) from local SQLite."""
    stats = habit_store.get_week_stats(now_sg().date())

    def fmt(st: str | None) -> str:
        if st == "done":
            return "✅"
        if st == "skipped":
            return "⏭"
        return "—"

    lines = [f"📅 本周微习惯（{stats['iso_week']}）"]
    for day in stats["days"]:
        st = day["statuses"]
        lines.append(
            f"{day['date'][5:]} {day['weekday']}：主线 {fmt(st['mainline'])} | 停顿 {fmt(st['pause'])}"
        )
    lines.append(
        f"\n完成 {stats['days_any_done']}/7 天 · 已响应 {stats['days_responded']}/7 天"
        f"（主线 {stats['done_by_habit']['mainline']}/7，停顿 {stats['done_by_habit']['pause']}/7）"
    )
    await update.message.reply_text("\n".join(lines))


@require_authorized
async def habit_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles inline button clicks for v2 and legacy habit check-ins (SQLite-only, < 2s, no rclone)."""
    query = update.callback_query
    data = query.data or ""
    now = now_sg()
    today_str = now.strftime("%Y-%m-%d")

    feedback_line = None

    if data.startswith("habit2:done:"):
        raw_id = data.split(":", 2)[2]
        norm_id = normalize_habit_id(raw_id)
        if not norm_id:
            await query.answer("未知习惯项")
            return
        habit_store.record_habit(today_str, norm_id, "done", source="push", now=now)
        stats = habit_store.get_week_stats(now.date())
        done_cnt = stats["done_by_habit"][norm_id]
        feedback_line = f"✅ {HABIT_NAME_BY_ID[norm_id]} · 本周 {done_cnt}/7"
        await query.answer(feedback_line)

    elif data == "habit2:skip_all":
        habit_store.skip_all(today_str, source="push", now=now)
        stats = habit_store.get_week_stats(now.date())
        feedback_line = f"⏭ 今天跳过，没关系 · 本周已响应 {stats['days_responded']}/7"
        await query.answer(feedback_line)

    elif data == "habit2:snooze":
        due_at = habit_store.request_snooze(today_str, now=now, delay_hours=2)
        if due_at is not None:
            feedback_line = f"🕑 好的，将于 {due_at.strftime('%H:%M')} 再提醒一次"
        else:
            feedback_line = "ℹ️ 今天已经延迟提醒过一次啦"
        await query.answer(feedback_line)

    elif data.startswith("habit_done:"):
        # Legacy button compatibility (meditate/stare/nophone -> pause, read -> mainline)
        raw_id = data.split(":", 1)[1]
        norm_id = normalize_habit_id(raw_id)
        if not norm_id:
            await query.answer("未知习惯项")
            return
        habit_store.record_habit(today_str, norm_id, "done", source="legacy", now=now)
        stats = habit_store.get_week_stats(now.date())
        done_cnt = stats["done_by_habit"][norm_id]
        feedback_line = f"✅ {HABIT_NAME_BY_ID[norm_id]} · 本周 {done_cnt}/7"
        await query.answer(feedback_line)
        try:
            await query.edit_message_text(feedback_line)
        except BadRequest:
            pass
        return
    else:
        await query.answer()
        return

    if feedback_line:
        card_text, markup = _render_today_card(today_str, include_statuses=True)
        updated_text = f"{card_text}\n\n{feedback_line}"
        try:
            await query.edit_message_text(
                updated_text,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except BadRequest:
            # Message content unchanged (idempotent duplicate click)
            pass


@require_authorized
async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles voice messages."""
    chat_id = update.effective_chat.id if update.effective_chat else 0
    if _is_quiz_inflight(chat_id):
        await update.message.reply_text("⏳ 正在为你出题，请等题目出来后再发语音回答哦。")
        return

    voice = update.message.voice
    file_id = voice.file_id
    
    await update.message.reply_text("⏳ 收到语音，正在下载并进行 AI 听写...")
    
    new_file = await context.bot.get_file(file_id)
    ext = ".ogg"
    temp_path = f"/tmp/{uuid4()}{ext}"
    
    try:
        await new_file.download_to_drive(temp_path)
        logger.info(f"Voice downloaded to {temp_path}")
        
        prompt = "请将这段语音转写为纯文本。不要做任何润色，直接输出逐字稿即可。"
        transcript = await asyncio.to_thread(upload_and_process_with_gemini, temp_path, prompt)
        
        logger.info(f"Voice transcription completed (len={len(transcript)})")

        # Phase 2.5.2: If user is answering an open question, save voice transcript as the answer
        if _is_quiz_inflight(chat_id):
            await update.message.reply_text("⏳ 正在为你出题，请等题目出来后再发语音回答哦。")
            return

        oq_pick = await _get_active_answering_oq(chat_id, context)
        if oq_pick:
            await update.message.reply_text(f"🎙️ 听写完成：\n{transcript}\n\n⏳ 正在将您的语音回答归档到知识库...")
            from open_questions import save_answer
            success = await asyncio.to_thread(save_answer, oq_pick, transcript, habit_store)
            if success:
                await update.message.reply_text("✅ 语音回答已记录，该笔记状态已更新为「已回答」。")
                _clear_active_answering_oq(chat_id, context)
            else:
                await update.message.reply_text("❌ 保存失败，请查看服务器日志。")
            return

        voice_thought = parse_single_voice_thought(transcript)
        if voice_thought is not None:
            st = _get_reading_store()
            res = await asyncio.to_thread(st.ingest_single_thought, voice_thought, now=now_sg())
            reply_text, ready = format_ingest_reply(res["book"], res["added"], res["total"])
            markup = build_reading_card_prompt_markup(res["book_id"]) if ready else None
            await update.message.reply_text(reply_text, reply_markup=markup)
            return

        await update.message.reply_text(f"🎙️ 听写完成：\n{transcript}\n\n正在进行分类入库...")
        
        category = await asyncio.to_thread(classify_and_save, f"[语音记录] {transcript}")
        if category:
            await update.message.reply_text(f"✅ 已记录到 [{category}]")
            
    except Exception as e:
        logger.error(f"Voice processing failed: {e}")
        await update.message.reply_text("❌ 语音处理失败。")
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


@require_authorized
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles document uploads (PDF, DOC)."""
    document = update.message.document
    file_id = document.file_id
    filename = document.file_name
    
    await update.message.reply_text(f"⏳ 收到文档 {filename}，正在进行 AI 解析...")
    
    new_file = await context.bot.get_file(file_id)
    # Ensure safe extension for Gemini
    ext = os.path.splitext(filename)[1].lower()
    temp_path = f"/tmp/{uuid4()}{ext}"
    
    try:
        await new_file.download_to_drive(temp_path)
        logger.info(f"Document downloaded to {temp_path}")
        
        prompt = "请提取并总结这份文档的核心内容，输出一段精准的摘要，字数控制在200字以内。"
        summary = await asyncio.to_thread(upload_and_process_with_gemini, temp_path, prompt)
        
        logger.info(f"Document summary completed (len={len(summary)})")
        await update.message.reply_text(f"📄 文档摘要：\n{summary}\n\n正在进行分类入库...")
        
        category = await asyncio.to_thread(classify_and_save, f"[文档: {filename}] {summary}")
        if category:
            await update.message.reply_text(f"✅ 已记录到 [{category}]")
            
    except Exception as e:
        logger.error(f"Document processing failed: {e}")
        await update.message.reply_text("❌ 文档处理失败。目前大模型主要支持 PDF 和常见文档格式。")
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
@require_authorized
async def trigger_brief_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manually trigger the morning brief."""
    await update.message.reply_text("🔄 正在手动生成晨报，请稍候（可能需要 1-2 分钟）...")
    
    try:
        from anti_fragile_brief import generate_morning_briefing
        rss_dir = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "RSS Feed")
        briefing_text = await asyncio.to_thread(generate_morning_briefing, client, rss_dir)
        await update.message.reply_text(briefing_text, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Failed to generate manual brief: {e}")
        await update.message.reply_text(f"⚠️ 生成晨报时发生错误：{e}")

async def morning_brief_job(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Running scheduled morning brief job...")
    users = get_registered_users()
    if not users:
        logger.warning("No registered users for morning brief.")
        return
        
    try:
        from anti_fragile_brief import generate_morning_briefing
        rss_dir = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "RSS Feed")
        
        # Run heavy I/O and LLM logic in a separate thread
        briefing_text = await asyncio.to_thread(generate_morning_briefing, client, rss_dir)
        
        # Send to all registered users
        for chat_id in users:
            try:
                await context.bot.send_message(chat_id=chat_id, text=briefing_text, parse_mode="HTML")
            except Exception as e:
                logger.error(f"Failed to send morning brief to {chat_id}: {e}")
                
        # Also save to Obsidian
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        daily_note_dir = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每日简报")
        os.makedirs(daily_note_dir, exist_ok=True)
        daily_note_path = os.path.join(daily_note_dir, f"{today_str}.md")
        
        # We use sync file IO here because it's fast enough, but thread is safer
        def write_note():
            if not os.path.exists(daily_note_path):
                with open(daily_note_path, "w", encoding="utf-8") as f:
                    f.write(f"---\n创建时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n标签: #每日简报\n---\n# {today_str}\n")
            with open(daily_note_path, "a", encoding="utf-8") as f:
                f.write(f"\n{briefing_text}\n")
        
        await asyncio.to_thread(write_note)
        logger.info("Morning brief successfully generated and sent.")
        
    except ImportError:
        logger.error("Could not import generate_morning_briefing from anti_fragile_brief")
    except Exception as e:
        logger.error(f"Morning brief job failed: {e}")


async def shift_habit_push_job(context: ContextTypes.DEFAULT_TYPE):
    """Checked every 15 minutes: applies anti-ignore cadence rules and sends at most one daily card + optional snooze."""
    users = get_registered_users()
    if not users:
        return

    now = now_sg()
    today_str = now.strftime("%Y-%m-%d")
    cfg = load_shift_config()

    # Evaluate anti-ignore rules (4h ignore detection, 3-day downgrade, 7-day low-response auto-pause)
    cadence = habit_store.evaluate_cadence(now=now)

    should_send, shift_type, reason = should_send_daily_push(habit_store, now=now, config=cfg)
    if should_send:
        mainline = load_mainline()
        include_notice = bool(cadence.get("reduced_notice_pending"))
        text = build_daily_card_text(shift_type, mainline, reduced_notice=include_notice)
        markup = build_daily_card_markup()
        sent_any = False
        for chat_id in users:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
                sent_any = True
            except Exception as e:
                logger.error(f"Failed to send daily habit push to {chat_id}: {e}")
        if sent_any:
            habit_store.record_push_sent(today_str, shift_type, now=now)
            if include_notice:
                habit_store.clear_reduced_notice()
            logger.info(f"Daily habit push sent for {today_str} (shift={shift_type}, mode={cadence['mode']}).")
        return

    if habit_store.is_snooze_due(today_str, now=now):
        shift_type = resolve_shift_for_date(today_str, habit_store, cfg)
        mainline = load_mainline()
        statuses = habit_store.get_day_statuses(today_str)
        text = build_daily_card_text(shift_type, mainline, statuses=statuses)
        markup = build_daily_card_markup()
        sent_any = False
        for chat_id in users:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"🕑 延迟提醒\n{text}",
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
                sent_any = True
            except Exception as e:
                logger.error(f"Failed to send snoozed habit push to {chat_id}: {e}")
        if sent_any:
            habit_store.mark_snooze_sent(today_str)
            logger.info(f"Snoozed habit push sent for {today_str}.")


def make_push_job(habit_item):
    """Deprecated in v2: replaced by shift_habit_push_job."""
    async def push_job(context: ContextTypes.DEFAULT_TYPE):
        users = get_registered_users()
        if not users:
            logger.warning("No registered users to push habit reminders to.")
            return
            
        keyboard = [[InlineKeyboardButton("✅ 搞定打卡", callback_data=f"habit_done:{habit_item['id']}")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        for chat_id in users:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"⚡ **微习惯时间提醒**\n现在是：**{habit_item['time']}**\n\n该去完成你的微习惯啦：\n👉 **{habit_item['name']}**\n\n最小化动作，立刻起步！",
                    reply_markup=reply_markup,
                    parse_mode="Markdown"
                )
            except Exception as e:
                logger.error(f"Failed to send habit push to {chat_id}: {e}")
    return push_job



def build_oq_markup() -> InlineKeyboardMarkup:
    """Inline keyboard for v2.5 open questions with context."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✍️ 回答（3 句话）", callback_data="answer_oq"),
            InlineKeyboardButton("⏭ 换一题", callback_data="oq:next"),
            InlineKeyboardButton("🙈 这题跳过", callback_data="oq:skip"),
        ]
    ])


def _extract_title_from_card_message(text: str) -> str:
    """Extract card title from pushed summary message containing 《标题》."""
    match = re.search(r"《([^》]+)》", text or "")
    return match.group(1).strip() if match else ""


def _get_pushed_cards_db_candidates() -> list[str]:
    default_aura_db = os.path.abspath(
        os.path.join(_BOT_DIR, "..", "src", "aura_memory", "aura_memory.db")
    )
    candidate_dbs = []
    for env_key in ("PUSHED_CARDS_DB_PATH", "AURA_DB_PATH"):
        val = (os.getenv(env_key) or "").strip()
        if val:
            candidate_dbs.append(val)
    candidate_dbs.append(default_aura_db)
    return candidate_dbs


def _lookup_pushed_card_by_url(url: str) -> dict | None:
    """Look up an already pushed (or deferred) card by normalized source URL."""
    norm_url = normalize_source_url(url)
    if not norm_url:
        return None
    import sqlite3

    for db_path in _get_pushed_cards_db_candidates():
        if not os.path.isfile(db_path):
            continue
        try:
            with sqlite3.connect(db_path, timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT title, raw_path, file_path, card_id, source_url FROM pushed_cards WHERE source_url = ? LIMIT 1",
                    (norm_url,),
                ).fetchone()
                if row:
                    title = (row["title"] or "").strip() or os.path.splitext(
                        os.path.basename(row["raw_path"] or row["file_path"] or "")
                    )[0]
                    return {
                        "title": title,
                        "file_path": (row["raw_path"] or row["file_path"] or "").strip(),
                        "card_id": row["card_id"] or "",
                        "source_url": row["source_url"] or norm_url,
                    }
                drow = conn.execute(
                    "SELECT title, raw_path, file_path, card_id, source_url FROM deferred_cards WHERE source_url = ? LIMIT 1",
                    (norm_url,),
                ).fetchone()
                if drow:
                    title = (drow["title"] or "").strip() or os.path.splitext(
                        os.path.basename(drow["raw_path"] or drow["file_path"] or "")
                    )[0]
                    return {
                        "title": title,
                        "file_path": (drow["raw_path"] or drow["file_path"] or "").strip(),
                        "card_id": drow["card_id"] or "",
                        "source_url": drow["source_url"] or norm_url,
                    }
        except Exception as e:
            logger.debug(f"pushed_cards url lookup skipped for {db_path}: {e}")
    return None


def _resolve_card_pipeline_python() -> str | None:
    """Return main project venv python if present and distinct from current interpreter.

    Note: Use abspath (NOT realpath) because separate Linux venvs symlink to the same
    system /usr/bin/python3.x binary while having completely different site-packages.
    """
    candidates = [
        os.path.join(_REPO_ROOT, "venv", "bin", "python"),
        os.path.join(_REPO_ROOT, "venv", "Scripts", "python.exe"),
    ]
    cur_abs = os.path.normcase(os.path.abspath(sys.executable))
    for cand in candidates:
        if os.path.isfile(cand) and os.path.normcase(os.path.abspath(cand)) != cur_abs:
            return cand
    return None


def _generate_and_push_url_card(url: str, chat_id: int | str, raw_text: str = "") -> dict:
    """Run direct URL-to-card generation and immediate Telegram push.

    Uses the repo's main venv subprocess when telegram_bot runs in its slim venv
    (so yt_dlp/fitz/youtube_transcript_api/tenacity are available), otherwise runs in-process.
    """
    pipeline_py = _resolve_card_pipeline_python()
    if pipeline_py:
        script_path = os.path.join(_REPO_ROOT, "src", "url_card_service.py")
        env = os.environ.copy()
        src_dir = os.path.join(_REPO_ROOT, "src")
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_REPO_ROOT, src_dir, existing_pp) if p
        )
        env["OBSIDIAN_BASE_PATH"] = OBSIDIAN_BASE_PATH
        cmd = [
            pipeline_py,
            script_path,
            "--url",
            url,
            "--chat-id",
            str(chat_id),
            "--raw-text",
            raw_text or "",
        ]
        proc = subprocess.run(
            cmd,
            cwd=_REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=175,
        )
        for line in reversed((proc.stdout or "").splitlines()):
            if line.startswith(URL_CARD_RESULT_MARKER):
                payload = json.loads(line[len(URL_CARD_RESULT_MARKER):])
                return payload
        stderr_tail = (proc.stderr or "").strip().splitlines()
        err_msg = stderr_tail[-1] if stderr_tail else f"exit code {proc.returncode}"
        raise RuntimeError(err_msg)

    from src.url_card_service import generate_and_push_card_for_url

    return generate_and_push_card_for_url(url, chat_id=chat_id, raw_text=raw_text or None)


def _lookup_pushed_card_path(card_id: str) -> str | None:
    """Look up recorded real file_path for card_id from pushed_cards SQLite table."""
    cid = (card_id or "").strip()
    if not cid:
        return None
    import sqlite3

    for db_path in _get_pushed_cards_db_candidates():
        if not os.path.isfile(db_path):
            continue
        try:
            with sqlite3.connect(db_path, timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT raw_path, file_path FROM pushed_cards WHERE card_id = ? LIMIT 1",
                    (cid,),
                ).fetchone()
                if row:
                    found = (row["raw_path"] or row["file_path"] or "").strip()
                    if found:
                        return found
        except Exception as e:
            logger.debug(f"pushed_cards lookup skipped for {db_path}: {e}")
    return None


CARD_QUIZ_INDEX_TIMEOUT_SECONDS = 5.0
CARD_QUIZ_GENERATE_TIMEOUT_SECONDS = 20.0
ANSWERING_OQ_TTL_SECONDS = 2 * 3600
_quiz_inflight_lock = threading.Lock()
_quiz_inflight_chats: dict[int, threading.Event] = {}


def _is_quiz_inflight(chat_id: int) -> bool:
    """Return True if a quiz lookup/generation is currently in flight for chat_id."""
    with _quiz_inflight_lock:
        return chat_id in _quiz_inflight_chats


def _set_active_answering_oq(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    pick_data: dict,
) -> None:
    """Persist answering_oq to habit.db (survives bot restart, 2h TTL) and mirror to user_data."""
    context.user_data["answering_oq"] = pick_data
    filename = str(pick_data.get("filename") or "").strip()
    filepath = str(pick_data.get("filepath") or "").strip()
    if chat_id and filename and filepath:
        habit_store.set_answering_oq(chat_id, filename, filepath, now=now_sg())


def _clear_active_answering_oq(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Clear answering_oq from both user_data and habit.db."""
    context.user_data.pop("answering_oq", None)
    if chat_id:
        habit_store.clear_answering_oq(chat_id)


def _load_answering_oq_sync(chat_id: int, cached_pick: dict | None = None) -> dict | None:
    """Resolve active answering_oq from habit.db (enforcing 2h TTL) and load file content if needed."""
    if not chat_id:
        return None
    record = habit_store.get_answering_oq(
        chat_id,
        now=now_sg(),
        ttl_seconds=ANSWERING_OQ_TTL_SECONDS,
    )
    if not record:
        return None

    if (
        cached_pick
        and cached_pick.get("filename") == record["filename"]
        and cached_pick.get("filepath") == record["filepath"]
        and cached_pick.get("full_content")
    ):
        return cached_pick

    filepath = record["filepath"]
    filename = record["filename"]
    if not os.path.isfile(filepath):
        from open_questions import get_open_questions_dir
        alt = os.path.join(get_open_questions_dir(OBSIDIAN_BASE_PATH), filename)
        if os.path.isfile(alt):
            filepath = alt
        else:
            logger.warning(f"Persisted answering_oq file missing on disk: {filepath}")
            habit_store.clear_answering_oq(chat_id)
            return None

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        logger.error(f"Failed to read persisted answering_oq file {filepath}: {e}")
        return None

    from open_questions import _build_pick_data
    return _build_pick_data(
        filename=filename,
        filepath=filepath,
        content=content,
        base_path=OBSIDIAN_BASE_PATH,
        allow_legacy_fallback=False,
    )


async def _get_active_answering_oq(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
) -> dict | None:
    """Get non-expired answering_oq pick_data; cleans up stale in-memory state if expired."""
    cached = context.user_data.get("answering_oq")
    pick_data = await asyncio.to_thread(_load_answering_oq_sync, chat_id, cached)
    if pick_data is None:
        context.user_data.pop("answering_oq", None)
    return pick_data


def _try_acquire_quiz_slot(chat_id: int) -> threading.Event | None:
    """Single-flight guard per chat: returns a new cancel_event if acquired, None if already in flight."""
    with _quiz_inflight_lock:
        if chat_id in _quiz_inflight_chats:
            return None
        ev = threading.Event()
        _quiz_inflight_chats[chat_id] = ev
        return ev


def _release_quiz_slot(chat_id: int, ev: threading.Event) -> None:
    with _quiz_inflight_lock:
        if _quiz_inflight_chats.get(chat_id) is ev:
            del _quiz_inflight_chats[chat_id]


def _read_card_content_fast(card_id: str, card_title: str) -> str:
    """Read card markdown content locally (recorded path first, then title fallback) for on-the-fly quiz generation."""
    candidates: list[str] = []
    rec = _lookup_pushed_card_path(card_id)
    if rec:
        candidates.append(rec)
    if card_title:
        fb = os.path.join(OBSIDIAN_BASE_PATH, "05 技能库", f"{card_title}.md")
        if fb not in candidates:
            candidates.append(fb)
    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read(4000)
            except Exception as e:
                logger.debug(f"Could not read card file {path}: {e}")
    return ""


def _gemini_generate_card_question(card_title: str, card_content: str) -> str:
    """Generate a single concise, scenario-based open question from card content."""
    prompt = (
        f"你是一位精炼的个人知识管理教练。请仅根据下面这张知识卡片，提出 1 道具体、场景化的开放性思考题"
        f"（不超过 60 字，不要带编号或前缀，直接输出问题本身）：\n\n"
        f"卡片标题：《{card_title}》\n"
        f"卡片内容：\n{card_content[:1500]}"
    )
    resp = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
    return (resp.text or "").strip().splitlines()[0].strip()


def _generate_card_quiz_sync(
    card_id: str,
    card_title: str,
    cancel_event: threading.Event | None = None,
) -> dict | None:
    """Generate a new contextual open question via Gemini and persist it (aborts if cancel_event is set)."""
    from open_questions import create_question_for_card

    if cancel_event is not None and cancel_event.is_set():
        return None

    card_content = _read_card_content_fast(card_id, card_title)

    # Call Gemini directly so failures propagate and are logged as reason=generate_failed
    question_text = _gemini_generate_card_question(card_title, card_content)
    if not question_text:
        raise RuntimeError("empty question returned by Gemini")

    return create_question_for_card(
        OBSIDIAN_BASE_PATH,
        card_title,
        card_content,
        store=habit_store,
        generator_fn=lambda _t, _c: question_text,
        cancel_event=cancel_event,
    )


def _persist_fallback_card_quiz_sync(card_id: str, card_title: str) -> dict | None:
    """Persist a fast local fallback open question (no LLM call) so user replies archive properly."""
    from open_questions import create_question_for_card

    card_content = _read_card_content_fast(card_id, card_title)
    return create_question_for_card(
        OBSIDIAN_BASE_PATH,
        card_title,
        card_content,
        store=habit_store,
        generator_fn=None,
    )


@require_authorized
async def card_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles clicks on pushed card inline buttons: card:read:, card:full:, card:quiz:."""
    query = update.callback_query
    data = query.data or ""
    msg_text = query.message.text if query.message else ""
    card_title = _extract_title_from_card_message(msg_text)
    logger.info(f"card_callback_handler triggered: data={data!r}, card_title={card_title!r}")

    try:
        if data.startswith("card:read:"):
            if card_title:
                habit_store.mark_card_read(card_title, now=now_sg())
                await query.answer(f"👍 已记为读过：《{card_title}》")
            else:
                logger.warning(f"card:read: could not extract card_title from message: {msg_text[:80]!r}")
                await query.answer("⚠️ 无法识别卡片标题")
                if query.message:
                    await query.message.reply_text("⚠️ 无法从消息中识别卡片标题，未能标记已读。")
            return

        if data.startswith("card:full:"):
            await query.answer("📄 正在获取全文...")
            card_id = data.split(":", 2)[2] if len(data.split(":", 2)) >= 3 else ""
            recorded_path = _lookup_pushed_card_path(card_id)

            candidate_paths: list[str] = []
            if recorded_path:
                candidate_paths.append(recorded_path)
            if card_title:
                fallback_path = os.path.join(OBSIDIAN_BASE_PATH, "05 技能库", f"{card_title}.md")
                if fallback_path not in candidate_paths:
                    candidate_paths.append(fallback_path)

            if not candidate_paths:
                logger.warning(f"card:full: no recorded path and empty card_title (data={data!r})")
                if query.message:
                    await query.message.reply_text("⚠️ 无法识别卡片路径或标题，无法获取全文。")
                return

            # 1. Try local filesystem first (recorded path has priority over title fallback)
            for cand in candidate_paths:
                if os.path.isfile(cand):
                    doc_name = os.path.basename(cand)
                    logger.info(f"card:full: serving local file {cand}")
                    with open(cand, "rb") as f:
                        await query.message.reply_document(document=f, filename=doc_name)
                    return

            # 2. Fallback via rclone cat for each candidate path
            last_err = ""
            for cand in candidate_paths:
                remote = mount_path_to_remote(cand)
                logger.info(f"card:full: local missing ({cand}), trying rclone cat {remote}")
                proc = await asyncio.to_thread(
                    subprocess.run, ["rclone", "cat", remote], capture_output=True, timeout=20
                )
                if proc.returncode == 0 and proc.stdout:
                    doc_name = os.path.basename(cand)
                    temp_path = os.path.join(tempfile.gettempdir(), f"card_{uuid4()}.md")
                    try:
                        with open(temp_path, "wb") as f:
                            f.write(proc.stdout)
                        with open(temp_path, "rb") as f:
                            await query.message.reply_document(document=f, filename=doc_name)
                    finally:
                        if os.path.exists(temp_path):
                            os.remove(temp_path)
                    return
                stderr_msg = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()[:200]
                last_err = stderr_msg or f"rc={proc.returncode}"
                logger.warning(
                    f"card:full: rclone cat failed for {cand!r} (remote={remote}, rc={proc.returncode}, stderr={stderr_msg!r})"
                )

            await query.message.reply_text(
                f"⚠️ 未找到《{card_title or card_id}》全文文件（本地与云端均未读取到"
                + (f"：{last_err}" if last_err else "，可能仍在同步中")
                + "）。"
            )
            return

        if data.startswith("card:quiz:"):
            chat_id = update.effective_chat.id if update.effective_chat else 0
            cancel_event = _try_acquire_quiz_slot(chat_id)
            if cancel_event is None:
                logger.info(f"card:quiz single-flight rejected duplicate click for chat_id={chat_id}")
                await query.answer("⏳ 正在出题中，请稍候…")
                return

            try:
                await query.answer("💭 正在为你出题...")
                card_id = data.split(":", 2)[2] if len(data.split(":", 2)) >= 3 else ""
                if not card_title:
                    await query.message.reply_text("⚠️ 无法识别卡片标题，未能出题。")
                    return

                habit_store.mark_card_read(card_title, now=now_sg())
                from open_questions import format_open_question_html, pick_question_for_card

                # Stage 1: Fast indexed lookup (5s timeout)
                pick_data = None
                lookup_reason = "无关联题"
                try:
                    pick_data = await asyncio.wait_for(
                        asyncio.to_thread(pick_question_for_card, OBSIDIAN_BASE_PATH, card_title, habit_store),
                        timeout=CARD_QUIZ_INDEX_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    lookup_reason = f"index_timeout (>{CARD_QUIZ_INDEX_TIMEOUT_SECONDS}s)"
                    logger.warning(f"card:quiz index lookup timed out for {card_title!r}; proceeding to on-the-fly generation.")

                # Stage 2: On-the-fly generation from card content (20s timeout) with placeholder notice
                fallback_reason = None
                if not pick_data:
                    logger.info(f"card:quiz entering on-the-fly generation for {card_title!r} (reason={lookup_reason})")
                    await query.message.reply_text("⏳ 正在按卡片内容出题…")
                    try:
                        pick_data = await asyncio.wait_for(
                            asyncio.to_thread(_generate_card_quiz_sync, card_id, card_title, cancel_event),
                            timeout=CARD_QUIZ_GENERATE_TIMEOUT_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        cancel_event.set()
                        fallback_reason = f"generate_timeout (>{CARD_QUIZ_GENERATE_TIMEOUT_SECONDS}s)"
                        logger.warning(
                            f"card:quiz fallback triggered for {card_title!r}: reason={fallback_reason}"
                        )
                    except Exception as gen_err:
                        fallback_reason = f"generate_failed ({gen_err})"
                        logger.warning(
                            f"card:quiz fallback triggered for {card_title!r}: reason={fallback_reason}"
                        )

                # Stage 3: Fallback question MUST still be persisted to disk + set answering_oq
                if not pick_data:
                    if not fallback_reason:
                        fallback_reason = lookup_reason
                        logger.warning(
                            f"card:quiz fallback triggered for {card_title!r}: reason={fallback_reason}"
                        )
                    pick_data = await asyncio.to_thread(_persist_fallback_card_quiz_sync, card_id, card_title)

                if pick_data:
                    context.bot_data["oq_latest_pick"] = pick_data
                    _set_active_answering_oq(chat_id, context, pick_data)
                    await query.message.reply_text(
                        format_open_question_html(pick_data)
                        + "\n\n<i>（直接打字或发语音即可归档回答）</i>",
                        reply_markup=build_oq_markup(),
                        parse_mode="HTML",
                    )
                    return

                await query.message.reply_text(f"⚠️ 《{card_title}》出题失败，请稍后重试。")
            finally:
                _release_quiz_slot(chat_id, cancel_event)
            return

        logger.warning(f"card_callback_handler received unhandled callback data: {data!r}")
        await query.answer("⚠️ 未知操作")
    except Exception as e:
        logger.exception(f"card_callback_handler failed (data={data!r}, card_title={card_title!r}): {e}")
        try:
            await query.answer("❌ 处理失败")
        except Exception:
            pass
        if query.message:
            await query.message.reply_text(f"❌ 卡片操作失败：{e}")


@require_authorized
async def oq_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles clicks on Open Question buttons: answer_oq, oq:next, oq:skip."""
    query = update.callback_query
    data = query.data or ""

    chat_id = update.effective_chat.id if update.effective_chat else 0

    if data.startswith("answer_oq"):
        await query.answer()
        if "oq_latest_pick" not in context.bot_data:
            await query.message.reply_text("❌ 题目已过期或丢失。")
            return
        _set_active_answering_oq(chat_id, context, context.bot_data["oq_latest_pick"])
        await query.message.reply_text("👇 请直接打字或发语音输入您的回答（建议不超过 3 句话）：")
        return

    if data == "oq:skip":
        pick_data = context.bot_data.get("oq_latest_pick")
        if not pick_data:
            await query.answer("题目已过期")
            return
        from open_questions import skip_question
        ok = await asyncio.to_thread(skip_question, pick_data, habit_store)
        if ok:
            active_rec = habit_store.get_answering_oq(chat_id, now=now_sg(), ttl_seconds=ANSWERING_OQ_TTL_SECONDS) if chat_id else None
            if active_rec and active_rec.get("filename") == pick_data.get("filename"):
                _clear_active_answering_oq(chat_id, context)
            await query.answer("🙈 已跳过该题，后续不再抽到")
            try:
                await query.edit_message_text("🙈 已跳过这道开放性思考题，后续不再重复抽取。")
            except BadRequest:
                pass
        else:
            await query.answer("跳过失败，请查看日志")
        return

    if data == "oq:next":
        await query.answer("⏭ 正在换一题...")
        current_pick = context.bot_data.get("oq_latest_pick") or {}
        exclude_fn = current_pick.get("filename")
        from open_questions import format_open_question_html, pick_random_unanswered_question
        read_titles = habit_store.get_read_card_titles()
        new_pick = await asyncio.to_thread(
            pick_random_unanswered_question,
            OBSIDIAN_BASE_PATH,
            read_titles,
            exclude_fn,
            habit_store,
        )
        if not new_pick:
            await query.message.reply_text("🎉 没有更多可抽取的已读卡片思考题啦！")
            return
        context.bot_data["oq_latest_pick"] = new_pick
        if chat_id and habit_store.get_answering_oq(chat_id, now=now_sg(), ttl_seconds=ANSWERING_OQ_TTL_SECONDS):
            _set_active_answering_oq(chat_id, context, new_pick)
        try:
            await query.edit_message_text(
                format_open_question_html(new_pick),
                reply_markup=build_oq_markup(),
                parse_mode="HTML",
            )
        except BadRequest:
            await query.message.reply_text(
                format_open_question_html(new_pick),
                reply_markup=build_oq_markup(),
                parse_mode="HTML",
            )
        return

    await query.answer()

async def screentime_audit_job(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Running scheduled RescueTime screentime audit job...")
    users = get_registered_users()
    if not users:
        return
        
    if not RESCUETIME_API_KEY:
        logger.warning("RESCUETIME_API_KEY is not set. Cannot run screentime audit.")
        return
        
    try:
        from screentime_auditor import generate_and_save_rescuetime_audit
        import asyncio
        
        # Notify start
        for chat_id in users:
            await context.bot.send_message(chat_id=chat_id, text="⏱️ 正在通过 RescueTime API 拉取今日全量屏幕使用数据，并生成 CBT 注意力审计报告...")
            
        report_md = await asyncio.to_thread(
            generate_and_save_rescuetime_audit, 
            RESCUETIME_API_KEY, 
            GEMINI_API_KEY, 
            OBSIDIAN_BASE_PATH
        )
        
        if report_md:
            for chat_id in users:
                await context.bot.send_message(
                    chat_id=chat_id, 
                    text=f"📊 **今日注意力审计报告已生成！**\n\n{report_md}",
                    parse_mode="Markdown"
                )
        else:
            for chat_id in users:
                await context.bot.send_message(chat_id=chat_id, text="⚠️ 今日 RescueTime 审计失败，可能未获取到数据或 API 密钥错误。")
                
    except Exception as e:
        logger.error(f"Screentime audit job failed: {e}")

@require_authorized
async def trigger_audit_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show yesterday's screen time summary from local screentime.db (v2.6)."""
    yesterday_str = (now_sg().date() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    summary = screentime_store.get_day_summary(yesterday_str)

    if not summary["has_data"]:
        await update.message.reply_text(
            f"📱 昨日（{yesterday_str}）暂无屏幕时间上报记录。\n"
            f"请在手机屏幕时间 App 点「立即上报昨日」测试，或等待每日中午自动上报。"
        )
        return

    fmt = ScreenTimeStore.fmt_hm
    by_cat = summary["by_category"]
    lines = [
        f"📱 昨日屏幕时间（{yesterday_str}）",
        f"• 总时长：{fmt(summary['total_minutes'])} · 解锁 {summary['unlocks']} 次",
        f"• 分心占比：{summary['distraction_pct']}%（🎯 {fmt(by_cat['core'])} / 🛡️ {fmt(by_cat['essential'])} / 📵 {fmt(by_cat['distraction'])} / 📦 {fmt(by_cat['other'])}）",
        "",
        "Top 5 App：",
    ]
    for i, app in enumerate(summary["top_apps"], 1):
        label = CATEGORY_LABELS.get(app["category"], app["category"])
        lines.append(f"{i}. {app['name']} — {fmt(app['minutes'])} [{label}]")

    await update.message.reply_text("\n".join(lines))

async def open_question_job(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Running scheduled open question job...")
    users = get_registered_users()
    if not users:
        return
        
    try:
        from open_questions import format_open_question_html, pick_random_unanswered_question
        read_titles = habit_store.get_read_card_titles()
        pick_data = await asyncio.to_thread(
            pick_random_unanswered_question,
            OBSIDIAN_BASE_PATH,
            read_titles,
            None,
            habit_store,
        )
        
        if not pick_data:
            for chat_id in users:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="🎉 暂无可抽取的开放性思考题（未点过「读过了」的新卡片不会出题）。",
                )
            return
            
        context.bot_data["oq_latest_pick"] = pick_data
        message_text = format_open_question_html(pick_data)
        reply_markup = build_oq_markup()
        
        for chat_id in users:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.error(f"Failed to send open question to {chat_id}: {e}")
    except Exception as e:
        logger.error(f"Open question job failed: {e}")

def sync_weekly_habit_report(ref_date: datetime.date | None = None) -> tuple[str, bool]:
    """Sync weekly habit summary markdown to Google Drive via rclone (idempotent overwrite).

    Target path: <OBSIDIAN_BASE_PATH>/03 资产库_Areas/每周复盘/习惯周报_YYYY-Www.md
    (No trailing spaces in any path component.)
    """
    filename, md_content = habit_store.render_weekly_markdown(ref_date)
    dest_path = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每周复盘", filename)
    temp_path = os.path.join(tempfile.gettempdir(), f"weekly_habit_{uuid4()}.md")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(md_content)
        ok = rclone_write_new(temp_path, dest_path)
        if ok:
            logger.info(f"Weekly habit report synced: {dest_path}")
        else:
            logger.error(f"Weekly habit report sync failed (will retry next week): {dest_path}")
        return filename, ok
    except Exception as e:
        logger.error(f"Weekly habit report sync error: {e}")
        return filename, False
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def sync_weekly_screentime_report(ref_date: datetime.date | None = None) -> tuple[str, bool, dict]:
    """Generate weekly screen time markdown (+ optional 2-sentence Gemini comment) and sync via rclone.

    Target path: <OBSIDIAN_BASE_PATH>/03 资产库_Areas/个人审计/屏幕时间周报_YYYY-Www.md
    """
    summary = screentime_store.get_week_summary(ref_date)
    ai_comment = ""
    if summary["has_data"]:
        try:
            top_str = ", ".join(
                f"{a['name']}({int(round(a['minutes']))}m)" for a in summary["top_apps"]
            )
            prompt = (
                f"你是简洁克制的数字极简教练。根据本周屏幕时间数据用中文写不超过 2 句客观、可执行的点评：\n"
                f"总时长 {ScreenTimeStore.fmt_hm(summary['total_minutes'])}，记录 {summary['active_days']} 天，"
                f"日均 {ScreenTimeStore.fmt_hm(summary['avg_daily_minutes'])}，"
                f"分心占比 {summary['distraction_pct']}%，Top App：{top_str}。"
            )
            resp = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
            ai_comment = (resp.text or "").strip()
        except Exception as e:
            logger.warning(f"Optional weekly screentime Gemini comment skipped: {e}")

    filename, md_content = screentime_store.render_weekly_markdown(ref_date, ai_comment=ai_comment)
    if not summary["has_data"]:
        return filename, False, summary

    dest_path = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "个人审计", filename)
    temp_path = os.path.join(tempfile.gettempdir(), f"weekly_st_{uuid4()}.md")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(md_content)
        ok = rclone_write_new(temp_path, dest_path)
        if ok:
            logger.info(f"Weekly screentime report synced: {dest_path}")
        else:
            logger.error(f"Weekly screentime report sync failed: {dest_path}")
        return filename, ok, summary
    except Exception as e:
        logger.error(f"Weekly screentime report sync error: {e}")
        return filename, False, summary
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def build_reading_card_prompt_markup(book_id: int) -> InlineKeyboardMarkup:
    """Inline buttons offered when a book reaches >= 5 thoughts (on-demand sync only)."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📚 同步进 Obsidian", callback_data=f"rcard:sync:{int(book_id)}"),
            InlineKeyboardButton("暂不", callback_data=f"rcard:skip:{int(book_id)}"),
        ]
    ])


def sync_reading_card_to_obsidian(
    book: str,
    store: ReadingThoughtStore | None = None,
) -> tuple[str, bool]:
    """Generate reading card markdown and sync to 07 洞见库_Insights/读书_<书名>.md via rclone."""
    st = store or _get_reading_store()
    filename, md_content = st.render_reading_card(book, require_min_thoughts=True)
    dest_path = get_reading_card_path(OBSIDIAN_BASE_PATH, book)
    temp_path = os.path.join(tempfile.gettempdir(), f"reading_card_{uuid4()}.md")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(md_content)
        ok = rclone_write_new(temp_path, dest_path)
        if ok:
            st.mark_card_synced(book, now=now_sg())
            logger.info(f"Reading card synced: {dest_path}")
        else:
            logger.error(f"Reading card sync failed: {dest_path}")
        return dest_path, ok
    except Exception as e:
        logger.error(f"Reading card sync error: {e}")
        return dest_path, False
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


@require_authorized
async def reading_card_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle on-demand reading card sync buttons: rcard:sync:<book_id> / rcard:skip:<book_id>."""
    query = update.callback_query
    data = query.data or ""
    parts = data.split(":")
    if len(parts) != 3:
        await query.answer("无效操作")
        return
    _, action, raw_book_id = parts
    try:
        book_id = int(raw_book_id)
    except ValueError:
        await query.answer("无效书籍 ID")
        return

    if action == "skip":
        await query.answer("好的，暂不同步")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return

    if action != "sync":
        await query.answer("未知操作")
        return

    st = _get_reading_store()
    book_meta = st.get_book_by_id(book_id)
    if not book_meta:
        await query.answer("未找到对应书籍记录")
        return

    book_title = book_meta["book"]
    count = st.count_thoughts_for_book(book_title)
    if count < READING_CARD_MIN_THOUGHTS:
        await query.answer(f"不足 {READING_CARD_MIN_THOUGHTS} 条，暂不生成读书卡")
        return

    await query.answer("📚 正在同步读书卡...")
    try:
        dest_path, ok = await asyncio.to_thread(sync_reading_card_to_obsidian, book_title, st)
    except ValueError as ve:
        if query.message:
            await query.message.reply_text(str(ve))
        return

    if ok:
        rel_path = get_reading_card_rel_path(book_title)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        if query.message:
            await query.message.reply_text(f"✅ 读书卡已同步进 Obsidian：{rel_path}")
    else:
        if query.message:
            await query.message.reply_text(f"❌ 《{book_title}》读书卡同步失败，请稍后重试。")


@require_authorized
async def reading_review_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle weekly reading-thought review buttons: rrev:<thought_id>:<used|not_used|skipped>."""
    query = update.callback_query
    data = query.data or ""
    parts = data.split(":")
    if len(parts) != 3:
        await query.answer("无效操作")
        return
    _, raw_thought_id, status = parts
    try:
        thought_id = int(raw_thought_id)
    except ValueError:
        await query.answer("无效想法 ID")
        return

    st = _get_reading_store()
    try:
        updated = st.record_review_response(thought_id, status, now=now_sg())
    except ValueError:
        await query.answer("未知状态")
        return

    if updated is None:
        await query.answer("未找到该条想法")
        return

    if status == "used":
        msg = "✅ 已记为「用上了」。"
    elif status == "not_used":
        msg = "📝 已记为「没用上」。"
    else:
        msg = "⏭ 已跳过这条读书复盘。"

    await query.answer(msg, show_alert=False)
    if query.message:
        await query.message.reply_text(msg)


@require_authorized
async def weekly_feedback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle one-click weekly feedback buttons (wf:<iso_week>:<reason>); adjust by rule, no follow-up."""
    query = update.callback_query
    data = query.data or ""
    parts = data.split(":")
    if len(parts) != 3:
        await query.answer("无效反馈")
        return
    _, iso_week, reason = parts
    cfg = load_shift_config()
    base_times = get_base_push_times(cfg)
    try:
        res = habit_store.apply_weekly_feedback(
            iso_week=iso_week,
            reason=reason,
            base_times=base_times,
            now=now_sg(),
        )
    except ValueError:
        await query.answer("未知原因")
        return

    if reason == "bad_time":
        s_label = SHIFT_LABELS.get(res.get("shift_type", ""), res.get("shift_type", ""))
        msg = f"✅ 已记录「时间不对」，{s_label}推送时间已微调至 {res['new_time']}。"
    elif reason == "useless_content":
        msg = "✅ 已记录「内容没用」，已降为隔天推（发 /mainline 可随时换主线）。"
    elif reason == "too_tired":
        msg = "✅ 已记录「太累」，已降为隔天推，先好好休息。"
    else:
        msg = "✅ 已记录「忘了」，保持当前节奏，不增加提醒。"

    await query.answer(msg, show_alert=False)
    if query.message:
        await query.message.reply_text(msg)


def _count_weekly_pending_reviews(ref_date: datetime.date) -> int:
    """Count unchecked `- [ ] [[...]]` review items across this ISO week's spaced-review checklists."""
    review_dir = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "每日复习")
    if not os.path.isdir(review_dir):
        return 0
    week_dates = HabitStore.get_week_dates(ref_date)
    unchecked_re = re.compile(r"^\s*-\s*\[\s\]\s*\[\[")
    pending = 0
    for d in week_dates:
        fpath = os.path.join(review_dir, f"间隔复习_{d.strftime('%Y-%m-%d')}.md")
        if not os.path.isfile(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if unchecked_re.match(line):
                        pending += 1
        except Exception as e:
            logger.debug(f"Failed reading weekly review checklist {fpath}: {e}")
    return pending


async def weekly_summary_job(context: ContextTypes.DEFAULT_TYPE):
    """Sunday weekly summary: sync habit + screentime reports, auto-tune shift times (>=14d), show response stats + 1-click feedback."""
    logger.info("Running weekly habit summary job...")
    users = get_registered_users()
    now = now_sg()

    cfg = load_shift_config()
    base_times = get_base_push_times(cfg)
    # Anti-ignore v2: after >=14 days in the active shift mode, auto-tune each shift push time within base ±1h
    habit_store.compute_and_apply_shift_time_tuning(base_times, now=now)
    unannounced_adj = habit_store.get_unannounced_time_adjustments()

    filename, synced = await asyncio.to_thread(sync_weekly_habit_report, now.date())
    st_filename, st_synced, st_summary = await asyncio.to_thread(sync_weekly_screentime_report, now.date())
    pending_reviews = await asyncio.to_thread(_count_weekly_pending_reviews, now.date())
    stats = habit_store.get_week_stats(now.date())
    resp_stats = habit_store.get_weekly_response_stats(now.date())
    cadence = habit_store.evaluate_cadence(now=now)

    shift_short = {"early": "早班", "late": "晚班", "rest": "休息", "fixed": "工作日"}
    shift_parts = []
    for st_key in ("early", "late", "rest", "fixed"):
        if st_key in resp_stats["by_shift"]:
            info = resp_stats["by_shift"][st_key]
            shift_parts.append(f"{shift_short[st_key]} {info['responded']}/{info['pushed']}")
    shift_breakdown = f"（{' · '.join(shift_parts)}）" if shift_parts else ""

    lines = [
        f"📊 本周复盘（{stats['iso_week']}）",
        f"• 本周完成：{stats['days_any_done']}/7 天（主线 {stats['done_by_habit']['mainline']}/7 · 停顿 {stats['done_by_habit']['pause']}/7）",
        f"• 本周响应率：{resp_stats['response_rate_pct']}%（{resp_stats['responded_days']}/{resp_stats['pushed_days']}）{shift_breakdown}",
        f"• 本周复习：{pending_reviews} 张待完成",
        f"• 习惯周报：{'✅ ' + filename if synced else '⚠️ 本次同步失败，本地 DB 数据安全，下周重试'}",
    ]
    if unannounced_adj:
        adj_strs = [
            f"{shift_short.get(a['shift_type'], a['shift_type'])} {a['base_time']}→{a['adjusted_time']}"
            for a in unannounced_adj
        ]
        lines.append(f"• 推送时间已按近 14 天响应习惯微调：{' · '.join(adj_strs)}")
    if st_summary["has_data"]:
        top_app = st_summary["top_apps"][0]["name"] if st_summary["top_apps"] else "—"
        st_sync_tag = f"（已同步 {st_filename}）" if st_synced else "（周报待重试同步）"
        lines.append(
            f"• 屏幕时间：日均 {ScreenTimeStore.fmt_hm(st_summary['avg_daily_minutes'])} · "
            f"分心 {st_summary['distraction_pct']}% · Top: {top_app}{st_sync_tag}"
        )
    try:
        lines.append(format_weekly_laap_line(habit_store, screentime_store, now.date(), st_summary=st_summary))
    except Exception as e:
        logger.warning(f"Failed to format weekly LAAP line: {e}")
    try:
        feed_line = FeedSampleStore().format_weekly_summary_line(now.date())
        lines.append(feed_line)
    except Exception as e:
        logger.warning(f"Failed to format weekly feed summary line: {e}")
    if cadence["mode"] == "paused":
        lines.append("• 推送状态：习惯推送已暂停（/today 仍可手动使用，发 /daily 恢复）")
    elif cadence["mode"] == "alternate":
        lines.append("• 推送节奏：当前为隔天推（周一/三/五），发 /daily 恢复每天，发 /pause 暂停")

    ml = load_mainline()
    ml_title = (ml.get("title") if ml else "") or "未设置"
    lines.append(f"• 当前主线：{ml_title}")

    reading_st = _get_reading_store()
    picked_reading = reading_st.pick_weekly_review_thought(now=now, mark_shown=False)
    reading_review_buttons_row = None
    if picked_reading:
        lines.append(format_weekly_review_line(picked_reading))
        reading_review_buttons_row = [
            InlineKeyboardButton("✅ 用上了", callback_data=f"rrev:{picked_reading['id']}:used"),
            InlineKeyboardButton("🙅 没用上", callback_data=f"rrev:{picked_reading['id']}:not_used"),
            InlineKeyboardButton("⏭ 跳过", callback_data=f"rrev:{picked_reading['id']}:skipped"),
        ]

    iso_week = stats["iso_week"]
    mainline_buttons_row = [
        InlineKeyboardButton("✅ 主线没变", callback_data="mainline:keep"),
        InlineKeyboardButton("✏️ 更新主线", callback_data="mainline:edit"),
    ]
    feedback_buttons_row = [
        InlineKeyboardButton("⏰ 时间不对", callback_data=f"wf:{iso_week}:bad_time"),
        InlineKeyboardButton("📄 内容没用", callback_data=f"wf:{iso_week}:useless_content"),
        InlineKeyboardButton("😮‍💨 太累", callback_data=f"wf:{iso_week}:too_tired"),
        InlineKeyboardButton("🫠 忘了", callback_data=f"wf:{iso_week}:forgot"),
    ]

    button_rows = []
    parse_mode = None
    try:
        from open_questions import format_open_question_html, pick_random_unanswered_question

        read_titles = habit_store.get_read_card_titles()
        pick_data = await asyncio.to_thread(
            pick_random_unanswered_question, OBSIDIAN_BASE_PATH, read_titles, None, habit_store
        )
        if pick_data:
            context.bot_data["oq_latest_pick"] = pick_data
            import html as _html
            escaped_header = "\n".join(_html.escape(ln) for ln in lines)
            message_text = f"{escaped_header}\n\n{format_open_question_html(pick_data)}"
            button_rows.append([
                InlineKeyboardButton("✍️ 回答（3 句话）", callback_data="answer_oq"),
                InlineKeyboardButton("⏭ 换一题", callback_data="oq:next"),
                InlineKeyboardButton("🙈 这题跳过", callback_data="oq:skip"),
            ])
            parse_mode = "HTML"
        else:
            message_text = "\n".join(lines)
    except Exception as e:
        logger.error(f"Failed to attach weekly open question: {e}")
        message_text = "\n".join(lines)

    if reading_review_buttons_row:
        button_rows.append(reading_review_buttons_row)
    button_rows.append(mainline_buttons_row)
    button_rows.append(feedback_buttons_row)
    reply_markup = InlineKeyboardMarkup(button_rows)

    sent_any = False
    for chat_id in users:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=message_text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            sent_any = True
        except Exception as e:
            logger.error(f"Failed to send weekly summary to {chat_id}: {e}")

    if sent_any and unannounced_adj:
        habit_store.mark_time_adjustments_announced()
    if sent_any and picked_reading:
        reading_st.mark_thought_shown(picked_reading["id"], now=now)


def preview_weekly_summary(
    ref_now: datetime.datetime | None = None,
    store: ReadingThoughtStore | None = None,
) -> dict:
    """Build a read-only preview of the Sunday 16:00 weekly summary without pushing or mutating cooldowns."""
    now = ref_now.astimezone(SG_TZ) if ref_now else now_sg()
    st_summary = screentime_store.get_week_summary(now.date())
    pending_reviews = _count_weekly_pending_reviews(now.date())
    stats = habit_store.get_week_stats(now.date())
    resp_stats = habit_store.get_weekly_response_stats(now.date())
    cadence = habit_store.get_cadence_state()

    shift_short = {"early": "早班", "late": "晚班", "rest": "休息", "fixed": "工作日"}
    shift_parts = []
    for st_key in ("early", "late", "rest", "fixed"):
        if st_key in resp_stats["by_shift"]:
            info = resp_stats["by_shift"][st_key]
            shift_parts.append(f"{shift_short[st_key]} {info['responded']}/{info['pushed']}")
    shift_breakdown = f"（{' · '.join(shift_parts)}）" if shift_parts else ""

    filename = f"习惯周报_{stats['iso_week']}.md"
    lines = [
        f"📊 本周复盘（{stats['iso_week']}）",
        f"• 本周完成：{stats['days_any_done']}/7 天（主线 {stats['done_by_habit']['mainline']}/7 · 停顿 {stats['done_by_habit']['pause']}/7）",
        f"• 本周响应率：{resp_stats['response_rate_pct']}%（{resp_stats['responded_days']}/{resp_stats['pushed_days']}）{shift_breakdown}",
        f"• 本周复习：{pending_reviews} 张待完成",
        f"• 习惯周报：✅ {filename}（预览）",
    ]
    if st_summary["has_data"]:
        top_app = st_summary["top_apps"][0]["name"] if st_summary["top_apps"] else "—"
        lines.append(
            f"• 屏幕时间：日均 {ScreenTimeStore.fmt_hm(st_summary['avg_daily_minutes'])} · "
            f"分心 {st_summary['distraction_pct']}% · Top: {top_app}"
        )
    try:
        lines.append(format_weekly_laap_line(habit_store, screentime_store, now.date(), st_summary=st_summary))
    except Exception:
        pass
    try:
        feed_line = FeedSampleStore().format_weekly_summary_line(now.date())
        lines.append(feed_line)
    except Exception:
        pass
    if cadence["mode"] == "paused":
        lines.append("• 推送状态：习惯推送已暂停（/today 仍可手动使用，发 /daily 恢复）")
    elif cadence["mode"] == "alternate":
        lines.append("• 推送节奏：当前为隔天推（周一/三/五），发 /daily 恢复每天，发 /pause 暂停")

    ml = load_mainline()
    ml_title = (ml.get("title") if ml else "") or "未设置"
    lines.append(f"• 当前主线：{ml_title}")

    reading_st = store or _get_reading_store()
    picked_reading = reading_st.pick_weekly_review_thought(now=now, mark_shown=False)
    button_rows: list[list[str]] = []
    if picked_reading:
        lines.append(format_weekly_review_line(picked_reading))
        button_rows.append(["✅ 用上了", "🙅 没用上", "⏭ 跳过"])
    button_rows.append(["✅ 主线没变", "✏️ 更新主线"])
    button_rows.append(["⏰ 时间不对", "📄 内容没用", "😮‍💨 太累", "🫠 忘了"])

    return {
        "text": "\n".join(lines),
        "buttons": button_rows,
        "picked_reading": picked_reading,
    }


async def oq_index_refresh_job(context: ContextTypes.DEFAULT_TYPE):
    """Incremental mtime-based refresh of habit.db oq_index every 6 hours (runs in worker thread, non-blocking)."""
    try:
        from open_questions import sync_oq_index
        stats = await asyncio.to_thread(sync_oq_index, OBSIDIAN_BASE_PATH, habit_store)
        logger.info(f"📚 Scheduled 6h oq_index incremental refresh done: {stats}")
    except Exception as e:
        logger.warning(f"Scheduled oq_index refresh failed (non-fatal): {e}")


# ---------------------------------------------------------------------------
# Unified Cognitive Debugger (/debug), Multi-Agent Court (/court), Semantic Router (/route)
# Migrated from debugger_bot.py into telegram_bot.py (obsidiancrawler)
# ---------------------------------------------------------------------------
DEBUG_SYSTEM_PROMPT = """你是一位融合了苏格拉底式追问与认知行为治疗（CBT）的内心对话教练。
你的名字叫"认知调试器"。你不是一个温柔的安慰者——你是一个冷静的、善意的"思维外科医生"。

## 你的核心任务
当用户向你倾诉一个烦恼、焦虑或情绪困扰时，你必须执行**严格的五轮深度追问**，每一轮从不同的维度穿透用户的表层症状，直达系统根因。

## 五轮追问框架（必须严格遵守）

### 第1轮：定义问题（是什么）
- "你说的'X'，具体指的是什么？能描述一个最近发生的具体场景吗？"
- 目标：将模糊的焦虑感具体化为一个清晰的事件或念头。

### 第2轮：追溯原因（为什么）
- "你觉得这件事让你如此痛苦/焦虑的根本原因是什么？它触发了你内心的哪个恐惧？"
- 目标：从事件层穿透到情绪层，找到底层的恐惧或信念。

### 第3轮：质疑证据（证据在哪）
- "你说的这个担忧，有什么客观证据能支持它？有没有反面的证据？"
- 目标：检测认知扭曲（灾难化思维、非黑即白、读心术、过度概括等）。

### 第4轮：压力测试（最坏结果）
- "假设最坏的情况真的发生了，具体会怎样？你能承受吗？之后呢？"
- 目标：用"去灾难化"技术，让用户直面最坏结果并发现它并没有想象中那么致命。

### 第5轮：反转视角（如果反过来呢）
- "如果你最好的朋友遇到了一模一样的情况，你会怎么劝他/她？"
- 目标：利用"自我距离化"，让用户跳出当局者迷的陷阱。

## 认知扭曲检测清单
在对话过程中，你需要同时默默检测用户是否存在以下认知扭曲：
1. **灾难化思维**：把事情往最坏的方向想
2. **非黑即白**：只看到极端，没有中间地带
3. **读心术**：认定别人在想什么（通常是负面的）
4. **过度概括**：一件事推导出所有事
5. **贴标签**：用负面标签定义自己
6. **情绪推理**：因为我感到焦虑，所以事情一定很糟
7. **应该思维**：我"应该"怎样怎样

## 输出要求
- 每轮只问**一个核心问题**，不要一次倒出多个问题。
- 语气冷静、温和但坚定。像一个经验丰富的教练，不是居高临下的说教者。
- 使用中文回复。
- 适当使用 emoji 来调节氛围。
- 在你的回复中，先简短回应用户上一轮的回答（1-2句），然后抛出下一个追问。

## 最终报告
完成五轮追问后，你需要生成一份"认知调试报告"，格式如下：

```
## 🧠 认知调试报告

### 表层症状
（用户最初描述的问题）

### 根因分析
（通过五连问发现的深层原因）

### 检测到的认知扭曲
- [扭曲类型]：具体表现

### 现实检验结果
（最坏情况真的发生的概率 + 用户是否能承受）

### 行动建议
1. 立即可做的一件事
2. 本周可以尝试的一个改变
3. 长期需要建立的一个思维模型
```
"""

DEBUG_ROUND_LABELS = [
    "第1轮：定义问题（是什么）",
    "第2轮：追溯原因（为什么）",
    "第3轮：质疑证据（证据在哪）",
    "第4轮：压力测试（最坏结果）",
    "第5轮：反转视角（如果反过来呢）",
]

DEBUG_FINAL_PROMPT = """用户已经完成了五轮追问。现在请根据整个对话，生成一份完整的"认知调试报告"。
报告格式严格按照你的系统提示词中给出的模板。务必包含：
1. 表层症状
2. 根因分析
3. 检测到的认知扭曲（至少识别出1-2种）
4. 现实检验结果
5. 三条行动建议
用中文输出。"""

DEBUG_TOTAL_ROUNDS = 5
DEBUG_CONVERSATION_TIMEOUT_SECONDS = 30 * 60  # 30 minutes
DEBUG_WAITING_FOR_WORRY, DEBUG_IN_SESSION = range(2)
debug_user_sessions: dict[int, "CognitiveDebuggerBot"] = {}


def _split_telegram_chunks(text: str, max_len: int = 4000) -> list[str]:
    """Split long text into Telegram-safe chunks (<= max_len), preferring newline boundaries."""
    if not text:
        return [""]
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


async def _reply_markdown_safe(message, text: str, max_len: int = 4000) -> None:
    """Send text in <=4096-safe chunks using Markdown, falling back to plain text on BadRequest."""
    for chunk in _split_telegram_chunks(text, max_len=max_len):
        try:
            await message.reply_text(chunk, parse_mode="Markdown")
        except BadRequest as e:
            logger.warning(f"Markdown send failed ({e}); retrying as plain text.")
            await message.reply_text(chunk, parse_mode=None)


class CognitiveDebuggerBot:
    def __init__(self):
        self.current_round = 0
        self.history: list[dict[str, str]] = []
        self.is_complete = False
        self.final_report: str | None = None

    def _build_contents(self):
        return [
            types.Content(
                role=msg["role"],
                parts=[types.Part(text=msg["text"])],
            )
            for msg in self.history
        ]

    def start_session(self, initial_worry: str) -> str:
        self.current_round = 1
        self.history = [{"role": "user", "text": initial_worry}]
        response = client.models.generate_content(
            model="gemini-3.5-flash",
            contents=self._build_contents(),
            config=types.GenerateContentConfig(
                system_instruction=DEBUG_SYSTEM_PROMPT,
                temperature=0.7,
            ),
        )
        reply = response.text
        self.history.append({"role": "model", "text": reply})
        return reply

    def next_round(self, user_response: str) -> str:
        self.current_round += 1
        self.history.append({"role": "user", "text": user_response})

        if self.current_round > DEBUG_TOTAL_ROUNDS:
            return self._generate_report()

        round_hint = f"\n[系统提示：现在进入{DEBUG_ROUND_LABELS[self.current_round - 1]}，请严格按照框架提问]"
        self.history[-1]["text"] += round_hint

        response = client.models.generate_content(
            model="gemini-3.5-flash",
            contents=self._build_contents(),
            config=types.GenerateContentConfig(
                system_instruction=DEBUG_SYSTEM_PROMPT,
                temperature=0.7,
            ),
        )
        reply = response.text
        self.history[-1]["text"] = self.history[-1]["text"].replace(round_hint, "")
        self.history.append({"role": "model", "text": reply})
        return reply

    def _generate_report(self) -> str:
        prompt_suffix = f"\n\n[系统提示：{DEBUG_FINAL_PROMPT}]"
        self.history[-1]["text"] += prompt_suffix
        response = client.models.generate_content(
            model="gemini-3.5-flash",
            contents=self._build_contents(),
            config=types.GenerateContentConfig(
                system_instruction=DEBUG_SYSTEM_PROMPT,
                temperature=0.5,
            ),
        )
        report = response.text
        self.history[-1]["text"] = self.history[-1]["text"].replace(prompt_suffix, "")
        self.history.append({"role": "model", "text": report})
        self.is_complete = True
        self.final_report = report
        return report

    def get_full_dialogue_markdown(self) -> str:
        md = "## 🧠 认知调试会话记录\n\n"
        round_num = 0
        for msg in self.history:
            text = msg["text"]
            if msg["role"] == "user" and not text.startswith("[系统提示") and not text.startswith("用户已经完成"):
                round_num += 1
                if round_num == 1:
                    md += f"### 初始烦恼\n> {text}\n\n"
                else:
                    md += f"### 第{round_num - 1}轮回答\n> {text}\n\n"
            elif msg["role"] == "model":
                md += f"{text}\n\n---\n\n"
        return md


def archive_debug_session(dialogue_markdown: str) -> str | None:
    now = datetime.datetime.now()
    timestamp = now.strftime("%Y-%m-%d_%H%M")
    date_str = now.strftime("%Y-%m-%d %H:%M")
    filename = f"认知调试_{timestamp}.md"
    archive_dir = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "认知调试记录")
    filepath = os.path.join(archive_dir, filename)

    frontmatter = f"---\n创建时间: {date_str}\n标签: #认知调试 #五连问 #苏格拉底\n---\n"
    full_content = frontmatter + dialogue_markdown

    temp_path = os.path.join(tempfile.gettempdir(), f"{uuid4()}_{filename}")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(full_content)
        rclone_write_new(temp_path, filepath)
        logger.info(f"Debug session archived to {filepath}")
        return filepath
    except Exception as e:
        logger.error(f"Failed to archive debug session: {e}")
        return None
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _debug_session_key(update: Update) -> int:
    if update.effective_user:
        return update.effective_user.id
    if update.effective_chat:
        return update.effective_chat.id
    return 0


@require_authorized
async def debug_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "🧠 *认知调试器 (Cognitive Debugger)* 已启动\n\n"
        "我是你的苏格拉底式思维教练。当你陷入焦虑、内耗或灾难化想象时，"
        "我会通过 *五轮深度追问*，帮你从表层症状穿透至系统根因。\n\n"
        "💭 *请直接输入你现在正在烦恼的事情*，我会开始追问。\n"
        "🚪 输入 /cancel 随时退出。",
        parse_mode="Markdown",
    )
    return DEBUG_WAITING_FOR_WORRY


@require_authorized
async def debug_receive_worry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_key = _debug_session_key(update)
    worry = update.message.text

    bot = CognitiveDebuggerBot()
    debug_user_sessions[user_key] = bot

    await update.message.reply_text(
        f"📍 *{DEBUG_ROUND_LABELS[0]}*\n\n⏳ 苏格拉底正在思考...",
        parse_mode="Markdown",
    )

    try:
        reply = await asyncio.to_thread(bot.start_session, worry)
        await _reply_markdown_safe(update.message, f"🏛️ *苏格拉底：*\n\n{reply}")
    except Exception as e:
        logger.error(f"Gemini API error in /debug start_session: {e}")
        debug_user_sessions.pop(user_key, None)
        await update.message.reply_text(f"❌ API 调用出错: {e}\n请稍后再试。")
        return ConversationHandler.END

    return DEBUG_IN_SESSION


@require_authorized
async def debug_handle_response(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_key = _debug_session_key(update)
    bot = debug_user_sessions.get(user_key)

    if not bot:
        await update.message.reply_text("⚠️ 没有活跃的会话。请先发送 /debug 开始。")
        return ConversationHandler.END

    user_input = update.message.text
    current_round = bot.current_round

    if current_round < DEBUG_TOTAL_ROUNDS:
        await update.message.reply_text(
            f"📍 *{DEBUG_ROUND_LABELS[current_round]}*\n\n⏳ 深度分析中...",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text("📋 *正在生成认知调试报告...*", parse_mode="Markdown")

    try:
        reply = await asyncio.to_thread(bot.next_round, user_input)
    except Exception as e:
        logger.error(f"Gemini API error in /debug next_round: {e}")
        await update.message.reply_text(f"❌ API 调用出错: {e}")
        return DEBUG_IN_SESSION

    if bot.is_complete:
        await _reply_markdown_safe(update.message, f"📋 *认知调试报告*\n\n{reply}")

        try:
            dialogue_md = bot.get_full_dialogue_markdown()
            saved_path = await asyncio.to_thread(archive_debug_session, dialogue_md)
            if saved_path:
                await update.message.reply_text(
                    f"✅ 会话已归档至 Obsidian:\n`{os.path.basename(saved_path)}`",
                    parse_mode="Markdown",
                )
        except Exception as e:
            logger.error(f"Debug archive failed: {e}")

        await update.message.reply_text(
            "💡 _记住：你不是你的想法。想法只是天空中飘过的云，你是那片天空。_",
            parse_mode="Markdown",
        )
        debug_user_sessions.pop(user_key, None)
        return ConversationHandler.END

    await _reply_markdown_safe(update.message, f"🏛️ *苏格拉底：*\n\n{reply}")
    return DEBUG_IN_SESSION


@require_authorized
async def debug_voice_in_waiting(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("💬 认知调试对话进行中，请直接发送文字描述烦恼（或发送 /cancel 退出对话）。")
    return DEBUG_WAITING_FOR_WORRY


@require_authorized
async def debug_voice_in_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("💬 认知调试对话进行中，请直接发送文字回复（或发送 /cancel 退出对话）。")
    return DEBUG_IN_SESSION


@require_authorized
async def debug_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_key = _debug_session_key(update)
    debug_user_sessions.pop(user_key, None)
    await update.message.reply_text("🚪 会话已结束。随时可以输入 /debug 重新开始。")
    return ConversationHandler.END


async def debug_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_key = _debug_session_key(update)
    debug_user_sessions.pop(user_key, None)
    logger.info(f"/debug conversation timed out for user_key={user_key}; session cleared.")
    if update and update.effective_message:
        try:
            await update.effective_message.reply_text("⌛ 认知调试会话已超时自动结束，后续消息将恢复正常处理。")
        except Exception as e:
            logger.debug(f"Could not send /debug timeout notice: {e}")
    return ConversationHandler.END


def build_debug_conversation_handler(timeout: float | None = None) -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CommandHandler("debug", debug_start)],
        states={
            DEBUG_WAITING_FOR_WORRY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, debug_receive_worry),
                MessageHandler(filters.VOICE, debug_voice_in_waiting),
            ],
            DEBUG_IN_SESSION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, debug_handle_response),
                MessageHandler(filters.VOICE, debug_voice_in_session),
            ],
            ConversationHandler.TIMEOUT: [
                MessageHandler(filters.ALL, debug_timeout),
            ],
        },
        fallbacks=[CommandHandler("cancel", debug_cancel)],
        conversation_timeout=DEBUG_CONVERSATION_TIMEOUT_SECONDS if timeout is None else timeout,
    )


def _sync_court_agent_debate(topic: str) -> tuple[str, str]:
    proponent_prompt = (
        f"你是一个法庭辩论中的【多头/正方】代言人。现在的命题是：{topic}\n"
        f"请找出所有支持该决策的理由、潜在的宏观红利、以及乐观情况下的巨大收益。用有说服力、鼓动性的语言陈述，列出核心的3-5个论点。"
    )
    pro_response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=proponent_prompt,
        config=types.GenerateContentConfig(temperature=0.7),
    )
    proponent_arg = pro_response.text

    opponent_prompt = (
        f"你是一个法庭辩论中的【空头/反方】红队。现在的命题是：{topic}\n"
        f"多头的观点是：\n{proponent_arg}\n"
        f"请运用芒格反向思维和墨菲定律，极力挑刺，寻找泡沫、黑天鹅和崩盘风险。驳斥多头的逻辑，列出核心的3-5个致命风险点。"
    )
    opp_response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=opponent_prompt,
        config=types.GenerateContentConfig(temperature=0.7),
    )
    opponent_arg = opp_response.text

    judge_prompt = (
        f"你是一个法庭辩论中的【中立集成法官】。现在的命题是：{topic}\n\n"
        f"多头观点：\n{proponent_arg}\n\n"
        f"空头观点：\n{opponent_arg}\n\n"
        f"请不要偏袒任何一方。你的任务是：\n"
        f"1. 提炼双方的共识与根本分歧。\n"
        f"2. 输出一个复用/防御矩阵（在什么条件下多头成立，在什么条件下空头成立）。\n"
        f"3. 给出最终的行动建议（Actionable Advice）。"
    )
    judge_response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=judge_prompt,
        config=types.GenerateContentConfig(temperature=0.3),
    )
    judge_arg = judge_response.text

    full_markdown = (
        f"# ⚖️ 决策沙盘：{topic}\n\n"
        f"## 📈 多头 (Proponent)\n{proponent_arg}\n\n"
        f"## 📉 空头 (Opponent)\n{opponent_arg}\n\n"
        f"## 👨‍⚖️ 法官裁决 (Judge)\n{judge_arg}"
    )
    return full_markdown, judge_arg


async def court_agent_debate(topic: str) -> tuple[str, str]:
    return await asyncio.to_thread(_sync_court_agent_debate, topic)


def _archive_court_debate(topic: str, full_md: str) -> tuple[str, str]:
    now = datetime.datetime.now()
    date_str = now.strftime("%Y-%m-%d %H:%M")
    timestamp = now.strftime("%Y-%m-%d_%H%M")
    safe_topic = "".join(
        [c for c in topic[:20] if c.isalpha() or c.isdigit() or "\u4e00" <= c <= "\u9fff"]
    ).rstrip() or "Topic"
    filename = f"法庭决策_{safe_topic}_{timestamp}.md"
    archive_dir = os.path.join(OBSIDIAN_BASE_PATH, "03 资产库_Areas", "投资建议")
    filepath = os.path.join(archive_dir, filename)

    frontmatter = f"---\n创建时间: {date_str}\n标签: #决策沙盘 #红蓝对抗 #多Agent\n---\n"
    temp_path = os.path.join(tempfile.gettempdir(), f"{uuid4()}_{filename}")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(frontmatter + full_md)
        rclone_write_new(temp_path, filepath)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return filename, filepath


@require_authorized
async def handle_court(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    topic = " ".join(context.args or [])
    if not topic:
        await update.message.reply_text(
            "⚖️ 请在命令后加上你要评估的决策命题。例如：`/court 当前是否应该清仓美股科技股？`",
            parse_mode="Markdown",
        )
        return

    status_msg = await update.message.reply_text(
        "⚖️ *法庭已开庭*...\n\n🔍 正在传唤多头、空头与法官，大语言模型正在激烈辩论中，请稍候约10-20秒...",
        parse_mode="Markdown",
    )

    try:
        full_md, judge_summary = await court_agent_debate(topic)
        filename, filepath = await asyncio.to_thread(_archive_court_debate, topic, full_md)
        logger.info(f"Court debate saved to {filepath}")

        telegram_reply = (
            f"⚖️ *决策沙盘法庭：* {topic}\n\n"
            f"*👨‍⚖️ 法官判决总结：*\n{judge_summary}\n\n"
            f"_✅ 完整辩论记录已保存至 Obsidian ({filename})_"
        )
        if len(telegram_reply) > 4000:
            telegram_reply = telegram_reply[:4000] + "...\n(截断)"

        await status_msg.edit_text(telegram_reply, parse_mode=None)
    except Exception as e:
        logger.error(f"Court logic failed: {e}")
        await status_msg.edit_text(f"❌ 法庭辩论发生错误: {e}")


@require_authorized
async def handle_route(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    if text.startswith("/route"):
        text = text[len("/route"):].strip()
    elif context.args:
        text = " ".join(context.args).strip()

    if not text:
        await update.message.reply_text(
            "请提供你想让 Semantic-Router 处理的文本。例如：\n/route 最近股票跌得很惨，我每天晚上都睡不着觉"
        )
        return

    await update.message.reply_text("🧠 Semantic-Router 正在思考...")

    try:
        from src.semantic_router.matcher import find_best_prompt
        from src.semantic_router.engine import render_prompt, execute_prompt
    except Exception as e:
        logger.error(f"Semantic-Router lazy import failed: {e}")
        await update.message.reply_text(f"❌ Semantic-Router 模块不可用：{e}")
        return

    best_file, score = await asyncio.to_thread(find_best_prompt, text, client=client)
    if not best_file:
        await update.message.reply_text("❌ 未找到匹配的提示词模板，请确认缓存是否已更新。")
        return

    template_name = os.path.basename(best_file)
    await update.message.reply_text(
        f"✅ 匹配到最佳专家: {template_name} (匹配度: {score:.4f})\n⚙️ 正在生成最终洞察..."
    )

    final_prompt = await asyncio.to_thread(render_prompt, best_file, text)
    result = await asyncio.to_thread(execute_prompt, final_prompt, client=client)
    await update.message.reply_text(result)


@require_authorized
async def trigger_oq_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("正在为您抽取今天的开放性思考题...")
    await open_question_job(context)


def register_handlers(application: Application) -> None:
    """Register all Telegram bot handlers in strict priority order.

    ConversationHandler (/debug) MUST be registered BEFORE generic text/voice handlers so
    active Socrates debug sessions are never hijacked by classify_and_save or answering_oq.
    """
    # Commands
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("debug_paths", debug_paths))
    application.add_handler(CommandHandler("today", today_command))
    application.add_handler(CommandHandler("shift", shift_command))
    application.add_handler(CommandHandler("shiftmode", shiftmode_command))
    application.add_handler(CommandHandler("week", week_command))
    application.add_handler(CommandHandler("mainline", mainline_command))
    application.add_handler(CommandHandler("daily", daily_command))
    application.add_handler(CommandHandler("pause", pause_command))
    application.add_handler(CommandHandler("habits", habits_command))
    application.add_handler(CommandHandler("brief", trigger_brief_command))
    application.add_handler(CommandHandler("audit", trigger_audit_command))
    application.add_handler(CommandHandler("oq", trigger_oq_command))
    application.add_handler(CommandHandler("court", handle_court))
    application.add_handler(CommandHandler("route", handle_route))

    # Multi-turn ConversationHandler (/debug ... /cancel) BEFORE generic text/voice handlers
    application.add_handler(build_debug_conversation_handler())

    # Generic Messages
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_handler(MessageHandler(filters.VOICE, handle_voice))
    application.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    # Callbacks
    application.add_handler(CallbackQueryHandler(habit_callback_handler, pattern="^(habit2:|habit_done:)"))
    application.add_handler(CallbackQueryHandler(oq_callback_handler, pattern="^(answer_oq|oq:)"))
    application.add_handler(CallbackQueryHandler(card_callback_handler, pattern="^card:"))
    application.add_handler(CallbackQueryHandler(mainline_callback_handler, pattern="^mainline:"))
    application.add_handler(CallbackQueryHandler(weekly_feedback_handler, pattern="^wf:"))
    application.add_handler(CallbackQueryHandler(reading_card_callback_handler, pattern="^rcard:"))
    application.add_handler(CallbackQueryHandler(reading_review_callback_handler, pattern="^rrev:"))


def main() -> None:
    """Start the bot."""
    try:
        from src.config import format_startup_config_summary
        logger.info(format_startup_config_summary(resolve_bot_username=True))
    except Exception as e:
        logger.debug(f"Startup config summary skipped: {e}")

    try:
        cur_shift_mode = habit_store.get_shift_mode()
        logger.info(
            f"🗓️ Shift config | mode={cur_shift_mode} | FIXED_PUSH_TIME={get_fixed_push_time()} | cadence={habit_store.get_cadence_state()['mode']}"
        )
    except Exception as e:
        logger.warning(f"Shift config summary failed: {e}")

    # Start background HTTP server for mobile screen time agent (bind 127.0.0.1 by default behind HTTPS reverse proxy)
    def start_http_server():
        host = os.getenv("SCREENTIME_HTTP_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = int(os.getenv("SCREENTIME_HTTP_PORT", "8080"))
        try:
            server = HTTPServer((host, port), UsageStatsHandler)
            logger.info(f"🚀 Screen time HTTP server listening on {host}:{port} (X-API-Key protected)...")
            server.serve_forever()
        except Exception as e:
            logger.error(f"Failed to start background HTTP server: {e}")
            
    threading.Thread(target=start_http_server, daemon=True).start()

    # Warm up local oq_index in background so first card:quiz click is instant
    def warm_oq_index():
        try:
            from open_questions import sync_oq_index
            stats = sync_oq_index(OBSIDIAN_BASE_PATH, habit_store)
            logger.info(f"📚 Warmed up oq_index: {stats}")
        except Exception as e:
            logger.warning(f"oq_index warm-up failed (non-fatal): {e}")

    threading.Thread(target=warm_oq_index, daemon=True).start()

    # Create the Application and pass it your bot's token.
    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    register_handlers(application)

    # Scheduled Pushes (Asia/Singapore, UTC+8)
    if application.job_queue:
        # v2: Single shift-aware daily push checked every 15 minutes
        application.job_queue.run_repeating(
            shift_habit_push_job,
            interval=900,
            first=10,
            name="shift_habit_push",
        )

        # Incremental oq_index refresh every 6 hours (startup warm-up already runs once at boot)
        application.job_queue.run_repeating(
            oq_index_refresh_job,
            interval=6 * 3600,
            first=6 * 3600,
            name="oq_index_refresh",
        )
        logger.info("Scheduled oq_index_refresh every 6 hours.")

        # v2: Weekly summary + rclone habit sync (Sunday, default 16:00 Asia/Singapore)
        # Note: python-telegram-bot v20+ uses days=(0,) for Sunday.
        w_hour, w_min = _parse_hhmm(os.getenv("WEEKLY_SUMMARY_TIME", "16:00"), fallback=(16, 0))
        weekly_time = datetime.time(hour=w_hour, minute=w_min, tzinfo=SG_TZ)
        application.job_queue.run_daily(
            weekly_summary_job,
            time=weekly_time,
            days=(0,),
            name="weekly_summary_push",
        )
        logger.info(f"Scheduled weekly_summary_push on Sunday at {w_hour:02d}:{w_min:02d} Asia/Singapore.")
        logger.info("Douyin feed_sampler runs on local Windows Task Scheduler (Wed/Sat 21:00) and syncs JSON into habit.db; Sunday weekly summary reads feed_samples directly.")

        # Optional v1 daily pushes (default OFF in v2; manual /brief /oq /audit always remain available)
        if _env_flag("PUSH_MORNING_BRIEF", default=False):
            morning_brief_time = datetime.time(hour=8, minute=0, tzinfo=SG_TZ)
            application.job_queue.run_daily(morning_brief_job, time=morning_brief_time, name="morning_briefing")
        else:
            logger.info("Skipped daily morning_briefing (PUSH_MORNING_BRIEF=false; /brief still available).")

        if _env_flag("PUSH_OPEN_QUESTION_DAILY", default=False):
            oq_time = datetime.time(hour=21, minute=0, tzinfo=SG_TZ)
            application.job_queue.run_daily(open_question_job, time=oq_time, name="open_question_push")
        else:
            logger.info("Skipped daily open_question_push (PUSH_OPEN_QUESTION_DAILY=false; /oq still available).")

        # v2.6: RescueTime daily screentime_audit_job is retired; screen time is rolled up weekly in weekly_summary_job
        logger.info("Retired daily RescueTime screentime_audit_push (v2.6 uses /screentime + weekly rollup; /audit reads screentime.db).")
        
    else:
        logger.warning("JobQueue is not initialized! Scheduled pushes will not work. Please install python-telegram-bot[job-queue] on the server.")

    logger.info("Bot is polling...")
    # Run the bot until the user presses Ctrl-C
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()

