"""spwa.mail — Template rendering and SMTP email sending.

Runtime API:
    from spwa import mail
    mail.send(to, subject, body)
    mail.send_template(to, template_path, vars={...})

Reads SMTP config from env vars (set by systemd on deploys):
    SPWA_SMTP_HOST, SPWA_SMTP_PORT, SPWA_SMTP_USER, SPWA_SMTP_PASS,
    SPWA_SMTP_FROM, SPWA_SMTP_STARTTLS ("1"/"0"), SPWA_SMTP_SSL ("1"/"0")

Dev-time capture:
    SPWA_MAIL_LOG=/path/to/mail.log
        When set, `send()` appends the email to that file instead of
        talking to SMTP. Nothing goes over the wire. Format is one block
        per email with a UTC timestamp header — grep-friendly, tail -f
        works. Ideal for iterating on templates without spamming inboxes.

If neither SPWA_MAIL_LOG nor SPWA_SMTP_HOST is set, `send()` silently drops
(useful when running local dev without configuring anything).
"""
from __future__ import annotations

import os
import re
import smtplib
import ssl
from datetime import datetime, timezone
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path


@dataclass
class SmtpConfig:
    host: str = ""
    port: int = 587
    user: str = ""
    password: str = ""
    from_addr: str = "noreply@localhost"
    starttls: bool = True
    ssl: bool = False


def _config_from_env() -> SmtpConfig:
    return SmtpConfig(
        host=os.environ.get("SPWA_SMTP_HOST", ""),
        port=int(os.environ.get("SPWA_SMTP_PORT", "587")),
        user=os.environ.get("SPWA_SMTP_USER", ""),
        password=os.environ.get("SPWA_SMTP_PASS", ""),
        from_addr=os.environ.get("SPWA_SMTP_FROM", "noreply@localhost"),
        starttls=os.environ.get("SPWA_SMTP_STARTTLS", "1") in ("1", "true", "yes"),
        ssl=os.environ.get("SPWA_SMTP_SSL", "0") in ("1", "true", "yes"),
    )


def render_template(template_path: str | Path, vars: dict) -> tuple[str, str]:
    """Load template, substitute {{variable}} placeholders, return (subject, body)."""
    content = Path(template_path).read_text(encoding="utf-8")

    def replacer(m: re.Match) -> str:
        return str(vars.get(m.group(1), ""))

    content = re.sub(r"\{\{(\w+)\}\}", replacer, content)

    match = re.match(r"Subject:\s*([^\n]*)\n\n?(.*)", content, re.DOTALL)
    if match:
        return match.group(1).strip(), match.group(2)
    return "(no subject)", content


def send(to: str, subject: str, body: str, cfg: SmtpConfig | None = None) -> None:
    """Send a plain-text email.

    If `SPWA_MAIL_LOG` is set, append to that file and return — no SMTP.
    If `SPWA_SMTP_HOST` is unset, silently drop.
    Otherwise talk to the configured SMTP server.
    """
    cfg = cfg or _config_from_env()

    log_path = os.environ.get("SPWA_MAIL_LOG")
    if log_path:
        _append_to_log(log_path, to, subject, body, cfg)
        return

    if not cfg.host:
        return

    msg = EmailMessage()
    msg["From"] = cfg.from_addr
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    if cfg.ssl:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(cfg.host, cfg.port, context=ctx, timeout=30) as s:
            if cfg.user:
                s.login(cfg.user, cfg.password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(cfg.host, cfg.port, timeout=30) as s:
            if cfg.starttls:
                s.starttls(context=ssl.create_default_context())
            if cfg.user:
                s.login(cfg.user, cfg.password)
            s.send_message(msg)


def send_template(to: str, template_path: str | Path, vars: dict,
                  cfg: SmtpConfig | None = None) -> None:
    subject, body = render_template(template_path, vars)
    send(to, subject, body, cfg)


def _append_to_log(path: str, to: str, subject: str, body: str, cfg: SmtpConfig) -> None:
    """Format one email block and append to path. Creates parent dirs."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    block = (
        f"===== {ts} =====\n"
        f"From:    {cfg.from_addr or '(unset)'}\n"
        f"To:      {to}\n"
        f"Subject: {subject}\n"
        f"\n"
        f"{body}"
        f"\n\n"
    )
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(block)
