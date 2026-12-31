"""Local Windows Playwright Douyin card generator & Lightsail publisher.

Flow:
1. Pulls pending Douyin URLs from Lightsail aura_memory.db (`douyin_retry_queue`) via SSH
   (or processes a single `--url` when specified).
2. Opens each Douyin video page locally using Playwright Chromium with `douyin_auth.json`,
   intercepting `aweme/v1/web/aweme/detail` to capture title/desc, author, duration, and play URLs.
3. Downloads audio via ffmpeg/HTTP, runs `JuicerEngine` to transcribe & generate an Obsidian card.
4. Uploads the `.md` card via `scp` to Lightsail `05 技能库`, then via `ssh` calls
   `telegram_notify.notify_new_card` (updates `pushed_cards` + pushes card with buttons)
   and removes the item from `douyin_retry_queue`.
5. On failure, marks the queue item as `failed` and sends a Telegram failure notice with
   title + reason (never generates a title-only placeholder card).
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from typing import Any

import requests
from dotenv import load_dotenv

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
for p in (REPO_ROOT, SRC_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

load_dotenv(os.path.join(REPO_ROOT, ".env"))

from src.feynman_juicer.juicer_engine import JuicerEngine  # noqa: E402
from src.url_card_service import (  # noqa: E402
    _safe_card_filename,
    parse_douyin_share_text,
)

logger = logging.getLogger(__name__)

DEFAULT_SSH_HOST = os.getenv("LIGHTSAIL_SSH_HOST", "ubuntu@13.229.53.129").strip()
DEFAULT_SSH_KEY = os.getenv(
    "LIGHTSAIL_SSH_KEY",
    os.path.join(REPO_ROOT, "LightsailDefaultKey-ap-southeast-1.pem"),
).strip()
REMOTE_REPO = "/home/ubuntu/Obsidian_Organizer"
REMOTE_VENV_PY = f"{REMOTE_REPO}/venv/bin/python"
REMOTE_SKILLS_DIR = "/mnt/gdrive/Obsidian/Knowledge Base/05 技能库"
REMOTE_AURA_DB = f"{REMOTE_REPO}/src/aura_memory/aura_memory.db"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _ssh_base_opts(key_path: str = DEFAULT_SSH_KEY) -> list[str]:
    opts = ["-o", "ConnectTimeout=15", "-o", "BatchMode=yes"]
    if key_path and os.path.isfile(key_path):
        opts = ["-i", key_path] + opts
    return opts


def _run_remote_python(py_code: str, host: str = DEFAULT_SSH_HOST, key_path: str = DEFAULT_SSH_KEY) -> str:
    b64 = base64.b64encode(py_code.encode("utf-8")).decode("ascii")
    remote_cmd = (
        f"cd {REMOTE_REPO} && "
        f"PYTHONPATH={REMOTE_REPO}:{REMOTE_REPO}/src "
        f"{REMOTE_VENV_PY} -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\""
    )
    proc = subprocess.run(
        ["ssh", *_ssh_base_opts(key_path), host, remote_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SSH remote python failed (rc={proc.returncode}): {proc.stderr.strip()[:300]}")
    return proc.stdout


def fetch_remote_pending_queue(
    host: str = DEFAULT_SSH_HOST,
    key_path: str = DEFAULT_SSH_KEY,
) -> list[dict[str, Any]]:
    """Fetch all pending items from Lightsail `douyin_retry_queue`."""
    code = f"""
import json
from src.url_card_service import DouyinRetryQueue
q = DouyinRetryQueue({REMOTE_AURA_DB!r})
print("__QUEUE__:" + json.dumps(q.list_pending(), ensure_ascii=False))
"""
    out = _run_remote_python(code, host=host, key_path=key_path)
    for line in reversed(out.splitlines()):
        if line.startswith("__QUEUE__:"):
            return json.loads(line[len("__QUEUE__:"):])
    return []


def resolve_douyin_auth_path() -> str | None:
    for cand in (
        os.path.join(REPO_ROOT, "douyin_auth.json"),
        os.path.join(REPO_ROOT, "lightsail_bot", "douyin_auth.json"),
    ):
        if os.path.isfile(cand):
            return cand
    return None


def resolve_douyin_video_url(url: str) -> tuple[str, str]:
    """Resolve short v.douyin.com link to canonical https://www.douyin.com/video/<id>."""
    target = url.strip()
    if "v.douyin.com" in target or "iesdouyin.com" in target:
        try:
            resp = requests.get(
                target,
                headers={"User-Agent": USER_AGENT},
                allow_redirects=False,
                timeout=10,
            )
            loc = resp.headers.get("Location") or resp.headers.get("location") or ""
            if loc:
                target = loc
        except Exception as e:
            logger.warning(f"Short link redirect check warning for {url}: {e}")

    m = re.search(r"(?:video|note)/(\d+)", target)
    if m:
        vid = m.group(1)
        return f"https://www.douyin.com/video/{vid}", vid
    return target, "douyin"


def intercept_douyin_detail_local(
    url: str,
    *,
    auth_path: str | None = None,
    headless: bool = True,
    wait_seconds: int = 35,
) -> dict[str, Any]:
    """Open Douyin video page locally with Playwright + douyin_auth.json and intercept aweme/detail API.

    Returns:
        {
            "video_id": str,
            "canonical_url": str,
            "title": str,
            "author": str,
            "duration_ms": int,
            "duration_sec": float,
            "play_urls": list[str],
            "audio_urls": list[str],
            "detail_captured": bool,
        }
    """
    from playwright.sync_api import sync_playwright

    canonical_url, video_id = resolve_douyin_video_url(url)
    state_file = auth_path or resolve_douyin_auth_path()
    logger.info(f"Opening Douyin video locally: {canonical_url} (auth={'yes' if state_file else 'no'})")

    result: dict[str, Any] = {
        "video_id": video_id,
        "canonical_url": canonical_url,
        "title": "",
        "author": "",
        "duration_ms": 0,
        "duration_sec": 0.0,
        "play_urls": [],
        "audio_urls": [],
        "detail_captured": False,
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
            ],
        )
        ctx_kwargs: dict[str, Any] = {
            "user_agent": USER_AGENT,
            "viewport": {"width": 1280, "height": 800},
            "locale": "zh-CN",
        }
        if state_file and os.path.isfile(state_file):
            ctx_kwargs["storage_state"] = state_file

        context = browser.new_context(**ctx_kwargs)
        page = context.new_page()

        def on_response(r):
            try:
                if "aweme/v1/web/aweme/detail" in r.url:
                    payload = r.json()
                    detail = payload.get("aweme_detail") or {}
                    if detail:
                        result["detail_captured"] = True
                        result["title"] = str(detail.get("desc") or "").strip()
                        author_obj = detail.get("author") or {}
                        result["author"] = str(author_obj.get("nickname") or "").strip()
                        vid_obj = detail.get("video") or {}
                        dur_ms = int(detail.get("duration") or vid_obj.get("duration") or 0)
                        result["duration_ms"] = dur_ms
                        result["duration_sec"] = round(dur_ms / 1000.0, 1) if dur_ms > 0 else 0.0
                        v_urls = (vid_obj.get("play_addr") or {}).get("url_list") or []
                        if not v_urls:
                            for br in (vid_obj.get("bit_rate") or []):
                                ulist = ((br or {}).get("play_addr") or {}).get("url_list") or []
                                v_urls.extend(ulist)
                        for u in v_urls:
                            if u and u not in result["play_urls"]:
                                result["play_urls"].append(u)
                        m_urls = ((detail.get("music") or {}).get("play_url") or {}).get("url_list") or []
                        for u in m_urls:
                            if u and u not in result["audio_urls"]:
                                result["audio_urls"].append(u)
                        logger.info(
                            f"Intercepted aweme/detail: title={result['title'][:50]!r}, "
                            f"author={result['author']!r}, duration={result['duration_sec']}s, "
                            f"play_urls={len(result['play_urls'])}"
                        )
                        return

                ct = (r.headers.get("content-type") or "").lower()
                if "media-audio" in r.url:
                    if r.url not in result["audio_urls"]:
                        result["audio_urls"].append(r.url)
                elif ("video" in ct or "audio" in ct) and any(
                    k in r.url for k in ("tos-cn", "douyinvod", "zjcdn.com", "bytevcloud")
                ):
                    if r.url not in result["play_urls"]:
                        result["play_urls"].append(r.url)
            except Exception as e:
                logger.debug(f"Response parse skip: {e}")

        page.on("response", on_response)
        try:
            page.goto(canonical_url, wait_until="domcontentloaded", timeout=25000)
        except Exception as e:
            logger.warning(f"page.goto warning (continuing wait): {e}")

        for sec in range(wait_seconds):
            page.wait_for_timeout(1000)
            if result["detail_captured"] and (result["play_urls"] or result["audio_urls"]):
                logger.info(f"Captured aweme detail + play URL on second {sec + 1}.")
                break
            if sec >= 12 and (result["play_urls"] or result["audio_urls"]):
                break

        browser.close()

    if not result["play_urls"] and not result["audio_urls"]:
        raise RuntimeError("本地浏览器未拦截到抖音 aweme/detail 播放地址（可能需要刷新 douyin_auth.json 登录态）")

    return result


def download_audio_local(
    play_urls: list[str],
    audio_urls: list[str],
    video_id: str,
    out_dir: str,
    proxy: str | None = None,
) -> str:
    """Download audio stream locally via ffmpeg or requests+ffmpeg."""
    os.makedirs(out_dir, exist_ok=True)
    out_file = os.path.join(out_dir, f"douyin_{video_id}_{uuid.uuid4().hex[:6]}.m4a")
    ffmpeg_bin = shutil.which("ffmpeg")

    # Prefer direct video CDN URLs (contain speech track), fallback to music/audio URLs
    candidates = [u for u in play_urls if any(k in u for k in ("zjcdn.com", "douyinvod", "tos-cn", "bytevcloud"))]
    candidates.extend(u for u in play_urls if u not in candidates)
    candidates.extend(u for u in audio_urls if u not in candidates)

    if not candidates:
        raise RuntimeError("无可用音视频播放地址")

    headers = {
        "User-Agent": USER_AGENT,
        "Referer": "https://www.douyin.com/",
    }
    proxies = {"http": proxy, "https": proxy} if proxy else None

    last_err = ""
    for stream_url in candidates[:4]:
        # 1. Try direct ffmpeg HTTP streaming (only when no SOCKS proxy; ffmpeg doesn't natively speak socks5)
        if ffmpeg_bin and not proxy:
            try:
                cmd = [
                    ffmpeg_bin, "-y",
                    "-headers", f"User-Agent: {USER_AGENT}\r\nReferer: https://www.douyin.com/\r\n",
                    "-i", stream_url,
                    "-vn", "-acodec", "aac", "-b:a", "32k", "-ar", "16000", "-ac", "1",
                    out_file,
                ]
                proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                if proc.returncode == 0 and os.path.isfile(out_file) and os.path.getsize(out_file) > 1000:
                    logger.info(f"Extracted audio via ffmpeg stream: {os.path.getsize(out_file)} bytes")
                    return out_file
            except Exception as e:
                last_err = str(e)

        # 2. Download via requests then extract audio with ffmpeg
        temp_bin = os.path.join(out_dir, f"raw_{video_id}_{uuid.uuid4().hex[:6]}.mp4")
        try:
            with requests.get(stream_url, headers=headers, proxies=proxies, stream=True, timeout=60) as r:
                r.raise_for_status()
                with open(temp_bin, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
            if os.path.getsize(temp_bin) < 1000:
                last_err = "下载流为空"
                continue
            if ffmpeg_bin:
                cmd = [
                    ffmpeg_bin, "-y", "-i", temp_bin,
                    "-vn", "-acodec", "aac", "-b:a", "32k", "-ar", "16000", "-ac", "1",
                    out_file,
                ]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
                if os.path.isfile(out_file) and os.path.getsize(out_file) > 1000:
                    return out_file
            else:
                os.replace(temp_bin, out_file)
                return out_file
        except Exception as e:
            last_err = str(e)
        finally:
            if os.path.exists(temp_bin):
                try:
                    os.remove(temp_bin)
                except OSError:
                    pass

    raise RuntimeError(f"本地下载音频失败：{last_err or '所有播放地址不可用'}")


def publish_card_to_lightsail(
    local_md_path: str,
    remote_filename: str,
    card_data: dict[str, Any],
    source_url: str,
    chat_id: str | int | None = None,
    host: str = DEFAULT_SSH_HOST,
    key_path: str = DEFAULT_SSH_KEY,
) -> dict[str, Any]:
    """SCP card .md to Lightsail skills dir, then SSH to update pushed_cards, push card, and dequeue."""
    remote_tmp_md = f"/tmp/dy_card_{uuid.uuid4().hex[:8]}.md"
    remote_tmp_meta = f"/tmp/dy_meta_{uuid.uuid4().hex[:8]}.json"
    remote_final_md = f"{REMOTE_SKILLS_DIR}/{remote_filename}"

    local_meta_path = os.path.join(tempfile.gettempdir(), f"dy_meta_{uuid.uuid4().hex[:8]}.json")
    meta_payload = {
        "remote_tmp_md": remote_tmp_md,
        "remote_final_md": remote_final_md,
        "card_data": card_data,
        "source_url": source_url,
        "chat_id": str(chat_id or ""),
    }
    try:
        with open(local_meta_path, "w", encoding="utf-8") as f:
            json.dump(meta_payload, f, ensure_ascii=False)

        subprocess.run(
            ["scp", *_ssh_base_opts(key_path), local_md_path, f"{host}:{remote_tmp_md}"],
            check=True,
            timeout=30,
        )
        subprocess.run(
            ["scp", *_ssh_base_opts(key_path), local_meta_path, f"{host}:{remote_tmp_meta}"],
            check=True,
            timeout=30,
        )
    finally:
        if os.path.exists(local_meta_path):
            os.remove(local_meta_path)

    code = f"""
import json, os, shutil
from dotenv import load_dotenv
load_dotenv("{REMOTE_REPO}/.env")
load_dotenv("{REMOTE_REPO}/lightsail_bot/.env", override=True)
from src.telegram_notify import PushedCardStore, notify_new_card
from src.url_card_service import DouyinRetryQueue

with open({remote_tmp_meta!r}, "r", encoding="utf-8") as f:
    meta = json.load(f)

try:
    os.makedirs(os.path.dirname(meta["remote_final_md"]), exist_ok=True)
    shutil.move(meta["remote_tmp_md"], meta["remote_final_md"])
    store = PushedCardStore({REMOTE_AURA_DB!r})
    ok = notify_new_card(
        meta["remote_final_md"],
        card_data=meta["card_data"],
        source="user_direct",
        store=store,
        source_url=meta["source_url"],
        ignore_quiet_hours=True,
        bypass_rate_limit=True,
        chat_id=meta["chat_id"] or None,
    )
    if not ok:
        raise RuntimeError("Lightsail notify_new_card returned False")
    DouyinRetryQueue({REMOTE_AURA_DB!r}).remove(meta["source_url"])
    print("__PUBLISHED__:" + json.dumps({{"pushed": True, "path": meta["remote_final_md"]}}, ensure_ascii=False))
finally:
    for p in ({remote_tmp_meta!r}, meta.get("remote_tmp_md", "")):
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
"""
    out = _run_remote_python(code, host=host, key_path=key_path)
    for line in reversed(out.splitlines()):
        if line.startswith("__PUBLISHED__:"):
            return json.loads(line[len("__PUBLISHED__:"):])
    raise RuntimeError(f"Unexpected remote publish output: {out[:200]}")


def report_failure_to_lightsail(
    source_url: str,
    title_hint: str,
    error_reason: str,
    chat_id: str | int | None = None,
    host: str = DEFAULT_SSH_HOST,
    key_path: str = DEFAULT_SSH_KEY,
) -> None:
    """Mark queue item as failed on Lightsail and notify user via Telegram (no title-only card)."""
    short_err = (error_reason or "未知错误").strip().replace("\n", " ")[:180]
    code = f"""
import os
from dotenv import load_dotenv
load_dotenv("{REMOTE_REPO}/.env")
load_dotenv("{REMOTE_REPO}/lightsail_bot/.env", override=True)
from src.telegram_notify import _send_telegram_message
from src.url_card_service import DouyinRetryQueue

q = DouyinRetryQueue({REMOTE_AURA_DB!r})
q.mark_failed({source_url!r}, {short_err!r})

token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
cid = ({str(chat_id or '')!r}).strip() or (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
if token and cid:
    msg = (
        "❌ 抖音制卡失败：《" + {title_hint!r} + "》\\n"
        "原因：" + {short_err!r} + "\\n"
        "原链接：" + {source_url!r}
    )
    _send_telegram_message(token, cid, msg)
print("__FAILED_REPORTED__:OK")
"""
    _run_remote_python(code, host=host, key_path=key_path)


def process_single_douyin_item(
    item: dict[str, Any],
    *,
    headless: bool = True,
    use_proxy: bool = False,
    host: str = DEFAULT_SSH_HOST,
    key_path: str = DEFAULT_SSH_KEY,
) -> dict[str, Any]:
    """End-to-end local processing of one queued Douyin URL."""
    url = item["url"]
    raw_text = item.get("raw_text") or ""
    chat_id = item.get("chat_id") or None
    parsed_hint = parse_douyin_share_text(raw_text, url)
    title_hint = parsed_hint["title"]

    temp_dir = tempfile.mkdtemp(prefix="douyin_local_")
    audio_path: str | None = None
    try:
        detail = intercept_douyin_detail_local(url, headless=headless)
        if detail["title"]:
            title_hint = detail["title"][:60]

        proxy = (os.getenv("DOUYIN_PROXY") or "").strip() if use_proxy else None
        audio_path = download_audio_local(
            detail["play_urls"],
            detail["audio_urls"],
            detail["video_id"],
            temp_dir,
            proxy=proxy or None,
        )

        engine = JuicerEngine()
        card_data = engine.juice_audio(audio_path)
        if not isinstance(card_data, dict):
            raise RuntimeError("JuicerEngine 返回数据格式无效")

        # Attach intercepted metadata
        card_data["source_url"] = url
        if detail["author"]:
            card_data.setdefault("author", detail["author"])
        if detail["duration_sec"]:
            card_data.setdefault("duration_sec", detail["duration_sec"])

        md_content = engine.render_obsidian_card(card_data, url)
        title = str(card_data.get("title") or title_hint or "Untitled").strip()
        safe_title = _safe_card_filename(title)
        remote_filename = f"{safe_title}.md"
        local_md = os.path.join(temp_dir, remote_filename)
        with open(local_md, "w", encoding="utf-8") as f:
            f.write(md_content)

        pub = publish_card_to_lightsail(
            local_md,
            remote_filename,
            card_data,
            source_url=url,
            chat_id=chat_id,
            host=host,
            key_path=key_path,
        )
        return {
            "status": "ok",
            "url": url,
            "card_title": title,
            "remote_path": pub.get("path"),
            "intercepted": {
                "title": detail["title"],
                "author": detail["author"],
                "duration_sec": detail["duration_sec"],
                "play_url_count": len(detail["play_urls"]),
                "audio_url_count": len(detail["audio_urls"]),
                "detail_captured": detail["detail_captured"],
            },
        }
    except Exception as e:
        logger.error(f"Local Douyin card generation failed for {url}: {e}")
        try:
            report_failure_to_lightsail(
                source_url=url,
                title_hint=title_hint,
                error_reason=str(e),
                chat_id=chat_id,
                host=host,
                key_path=key_path,
            )
        except Exception as rep_err:
            logger.error(f"Failed to report failure to Lightsail: {rep_err}")
        return {
            "status": "failed",
            "url": url,
            "title_hint": title_hint,
            "error": str(e),
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Local Playwright Douyin card worker.")
    parser.add_argument("--url", default="", help="Process a single Douyin URL instead of pulling remote queue")
    parser.add_argument("--raw-text", default="", help="Optional original share copy for --url")
    parser.add_argument("--chat-id", default="", help="Optional target Telegram chat_id")
    parser.add_argument("--headed", action="store_true", help="Run Chromium in visible headed mode")
    parser.add_argument("--use-proxy", action="store_true", help="Route audio download through DOUYIN_PROXY")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    if args.url:
        items = [{"url": args.url.strip(), "raw_text": args.raw_text, "chat_id": args.chat_id}]
    else:
        items = fetch_remote_pending_queue()
        logger.info(f"Fetched {len(items)} pending Douyin queue item(s) from Lightsail.")

    if not items:
        return 0

    results = []
    for item in items:
        res = process_single_douyin_item(
            item,
            headless=not args.headed,
            use_proxy=args.use_proxy,
        )
        results.append(res)
        print(json.dumps(res, ensure_ascii=False), flush=True)

    return 0 if all(r["status"] == "ok" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
