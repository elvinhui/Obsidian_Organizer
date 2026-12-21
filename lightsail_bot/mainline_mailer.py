"""SMTP email notifier for /mainline updates (including weekly-summary inline edit path).

Reads SMTP credentials exclusively from environment variables (never hardcoded, never logged):
- SMTP_USER: sender email address (e.g. yourname@gmail.com)
- SMTP_APP_PASSWORD: SMTP app-specific password
- SMTP_HOST (optional): overrides inferred SMTP server host
- SMTP_PORT (optional): overrides inferred SMTP port (465 -> SSL, others -> STARTTLS)
- MAINLINE_NOTIFY_TO (optional): defaults to elvinhui@muse.ai
"""

from __future__ import annotations

from email.message import EmailMessage
import logging
import os
import smtplib
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_NOTIFY_TO = "elvinhui@muse.ai"
DEFAULT_SMTP_TIMEOUT_SECONDS = 15.0

_DOMAIN_SMTP_DEFAULTS: dict[str, tuple[str, int]] = {
    "gmail.com": ("smtp.gmail.com", 465),
    "googlemail.com": ("smtp.gmail.com", 465),
    "qq.com": ("smtp.qq.com", 465),
    "163.com": ("smtp.163.com", 465),
    "126.com": ("smtp.126.com", 465),
    "outlook.com": ("smtp.office365.com", 587),
    "hotmail.com": ("smtp.office365.com", 587),
    "live.com": ("smtp.office365.com", 587),
    "icloud.com": ("smtp.mail.me.com", 587),
    "me.com": ("smtp.mail.me.com", 587),
}


def resolve_smtp_server(smtp_user: str) -> tuple[str, int]:
    """Resolve (host, port) from SMTP_HOST/SMTP_PORT env vars or sender domain defaults."""
    env_host = (os.getenv("SMTP_HOST") or "").strip()
    env_port_raw = (os.getenv("SMTP_PORT") or "").strip()

    domain = smtp_user.rsplit("@", 1)[-1].lower().strip() if "@" in smtp_user else ""
    default_host, default_port = _DOMAIN_SMTP_DEFAULTS.get(domain, ("smtp.gmail.com", 465))

    host = env_host or default_host
    port = default_port
    if env_port_raw:
        try:
            port = int(env_port_raw)
        except ValueError:
            logger.warning("Invalid SMTP_PORT env var; falling back to default port %s.", default_port)
    return host, port


def build_mainline_email_message(
    smtp_user: str,
    to_addr: str,
    old_title: str,
    new_title: str,
    url: str,
    updated_at: str,
) -> EmailMessage:
    """Build UTF-8 plain-text EmailMessage for mainline update notification."""
    clean_old = (old_title or "").strip() or "（无）"
    clean_new = (new_title or "").strip() or "（无）"
    clean_url = (url or "").strip() or "（无）"
    clean_ts = (updated_at or "").strip() or "（未记录）"

    msg = EmailMessage()
    msg["Subject"] = f"[mainline] {clean_new}"
    msg["From"] = smtp_user
    msg["To"] = to_addr
    msg.set_content(
        f"旧标题：{clean_old}\n"
        f"新标题：{clean_new}\n"
        f"链接：{clean_url}\n"
        f"更新时间：{clean_ts}\n",
        charset="utf-8",
    )
    return msg


def send_mainline_update_email(
    old_title: str,
    new_title: str,
    url: str,
    updated_at: str,
    to_addr: str | None = None,
    timeout: float = DEFAULT_SMTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Send mainline update notification via SMTP.

    Never raises exceptions and never logs credentials/passwords.
    Returns one of:
    - {"ok": True, "status": "sent", "to": ..., "subject": ...}
    - {"ok": False, "status": "unconfigured", "missing": [...], "notice": "邮件桥未配置..."}
    - {"ok": False, "status": "failed", "error_type": ..., "notice": "..."}
    """
    smtp_user = (os.getenv("SMTP_USER") or "").strip()
    smtp_pass = (os.getenv("SMTP_APP_PASSWORD") or "").strip()
    target_to = (to_addr or os.getenv("MAINLINE_NOTIFY_TO") or DEFAULT_NOTIFY_TO).strip() or DEFAULT_NOTIFY_TO

    missing = []
    if not smtp_user:
        missing.append("SMTP_USER")
    if not smtp_pass:
        missing.append("SMTP_APP_PASSWORD")
    if missing:
        logger.warning("Mainline email bridge not configured (missing: %s).", ", ".join(missing))
        return {
            "ok": False,
            "status": "unconfigured",
            "missing": missing,
            "to": target_to,
            "notice": f"邮件桥未配置（缺少 {', '.join(missing)}）",
        }

    host, port = resolve_smtp_server(smtp_user)
    msg = build_mainline_email_message(
        smtp_user=smtp_user,
        to_addr=target_to,
        old_title=old_title,
        new_title=new_title,
        url=url,
        updated_at=updated_at,
    )

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=timeout) as server:
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        logger.info("Mainline update email sent to %s (subject=%s).", target_to, msg["Subject"])
        return {
            "ok": True,
            "status": "sent",
            "to": target_to,
            "subject": str(msg["Subject"]),
            "notice": f"已发送更新邮件至 {target_to}",
        }
    except Exception as e:
        err_type = type(e).__name__
        logger.error("Failed to send mainline update email to %s via %s:%s (%s).", target_to, host, port, err_type)
        return {
            "ok": False,
            "status": "failed",
            "to": target_to,
            "error_type": err_type,
            "notice": f"邮件通知发送失败（{err_type}），主线已正常更新",
        }


def format_mainline_email_reply_suffix(mail_result: dict[str, Any]) -> str:
    """Format a single-line status suffix appended to the Telegram /mainline confirmation."""
    status = mail_result.get("status")
    notice = (mail_result.get("notice") or "").strip()
    if status == "sent":
        return f"\n📧 {notice}"
    if status == "unconfigured":
        return f"\n⚠️ {notice or '邮件桥未配置'}"
    return f"\n⚠️ {notice or '邮件通知发送失败，主线已正常更新'}"
