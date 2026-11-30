"""
core/mailer.py — Серверный почтовый модуль портала «ПУЛЬС — Транспортная логистика».

До подключения корпоративного SMTP-сервера отправка писем отключена (is_mail_enabled() == False).
Заготовка send_emails_via_smtp() на стандартном smtplib готова к включению через env:
MAIL_SENDING_ENABLED=1, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM, SMTP_USE_TLS, SMTP_USE_SSL.
"""

from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage
from typing import Any, Iterable

from core import server_config

MAIL_DISABLED_MESSAGE = "Отправка почты временно отключена до подключения корпоративного SMTP-сервера."


def is_mail_enabled() -> bool:
    return server_config.is_mail_enabled()


def send_emails_via_smtp(emails: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Отправляет список писем через корпоративный SMTP (вызывается только при is_mail_enabled() == True)."""
    if not is_mail_enabled():
        raise RuntimeError(MAIL_DISABLED_MESSAGE)

    host = (os.environ.get("SMTP_HOST") or "").strip()
    port = int((os.environ.get("SMTP_PORT") or "587").strip())
    user = (os.environ.get("SMTP_USER") or "").strip()
    password = os.environ.get("SMTP_PASSWORD") or ""
    from_addr = (os.environ.get("SMTP_FROM") or user or "noreply@localhost").strip()
    use_tls = (os.environ.get("SMTP_USE_TLS") or "1").strip().lower() in ("1", "true", "yes", "on")
    use_ssl = (os.environ.get("SMTP_USE_SSL") or "0").strip().lower() in ("1", "true", "yes", "on")
    timeout_sec = float((os.environ.get("SMTP_TIMEOUT_SEC") or "15").strip())

    sent = 0
    failed = 0
    errors: list[str] = []

    smtp_cls = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    with smtp_cls(host, port, timeout=timeout_sec) as client:
        if not use_ssl and use_tls:
            client.starttls()
        if user:
            client.login(user, password)

        for item in emails:
            to_addr = str(item.get("to") or "").strip()
            subject = str(item.get("subject") or "").strip()
            html_body = str(item.get("html_body") or item.get("body") or "")
            cc_addr = str(item.get("cc") or "").strip()
            attachments = item.get("attachments") or []
            if not to_addr:
                failed += 1
                errors.append("Пустой адрес получателя")
                continue

            msg = EmailMessage()
            msg["From"] = from_addr
            msg["To"] = to_addr
            if cc_addr:
                msg["Cc"] = cc_addr
            msg["Subject"] = subject
            msg.set_content(html_body, subtype="html", charset="utf-8")

            for att in attachments:
                path = att.get("path") if isinstance(att, dict) else str(att)
                if path and os.path.isfile(path):
                    with open(path, "rb") as f:
                        data = f.read()
                    filename = (att.get("filename") if isinstance(att, dict) else None) or os.path.basename(path)
                    msg.add_attachment(
                        data,
                        maintype="application",
                        subtype="octet-stream",
                        filename=filename,
                    )

            try:
                client.send_message(msg)
                sent += 1
            except Exception as exc:
                failed += 1
                errors.append(f"{to_addr}: {exc}")

    return {"sent": sent, "failed": failed, "errors": errors}
