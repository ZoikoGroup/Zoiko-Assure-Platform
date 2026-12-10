"""Outbound email for account verification and password reset (app/registration.py).

Delivery, in order:

* SMTP, when ``ZA_SMTP_HOST`` is set: ``ZA_SMTP_PORT`` (default 587), ``ZA_SMTP_SECURITY`` (``starttls``, the default;
  ``ssl``; or ``none``, development relays only), ``ZA_SMTP_USERNAME`` / ``ZA_SMTP_PASSWORD`` (optional) and
  ``ZA_MAIL_FROM`` (required). TLS always verifies the server certificate and host name. A misconfigured SMTP setup (no
  ``ZA_MAIL_FROM``; a ``ZA_SMTP_SECURITY`` other than those three; ``none`` outside development and test) delivers
  nothing: ``deliverable()`` is False, so the flows answer 503 rather than claim to have sent mail, and nothing is ever
  sent, or authenticated, over an unencrypted connection by mistake.
* Otherwise, only where ``ZA_ENVIRONMENT`` is ``development`` or ``test``: the development outbox. Each message is
  written as an ``.eml`` file under ``<ZA_DATA_DIR>/mail-outbox`` (``backend/var`` is git-ignored), so a developer can
  open the link it carries. Nothing is sent.
* Otherwise email cannot be delivered: ``deliverable()`` is False and the flows that need it answer 503 instead of
  pretending to have sent anything.

Message bodies carry single-use links. They are never logged; the log names only the outbox file or the recipient's
domain.
"""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import make_msgid

from .db import DATA_DIR
from .platform import sha256_hex

log = logging.getLogger(__name__)

OUTBOX_ENVIRONMENTS = frozenset({"development", "test"})


class MailUnavailable(RuntimeError):
    """No configured way to deliver email; the caller answers 503."""


@dataclass(frozen=True)
class Message:
    to: str
    subject: str
    text: str
    kind: str  # verify_email, reset_password, ... (names the outbox file; never the content)


# The most recent messages written to the development outbox in this process (tests read them; never SMTP mail).
outbox_sent: list[Message] = []


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _development() -> bool:
    return _env("ZA_ENVIRONMENT").lower() in OUTBOX_ENVIRONMENTS


def smtp_problem() -> str | None:
    """Why the configured SMTP delivery must not be used, or None. Names settings only, never their values."""
    if not _env("ZA_MAIL_FROM"):
        return "ZA_MAIL_FROM is not set"
    security = _env("ZA_SMTP_SECURITY", "starttls").lower()
    if security not in ("starttls", "ssl", "none"):
        return "ZA_SMTP_SECURITY is not one of starttls, ssl or none"
    if security == "none" and not _development():
        return "ZA_SMTP_SECURITY=none (no TLS) is allowed only in development and test"
    return None


def mode() -> str:
    """``smtp``, ``outbox`` or ``none``. A misconfigured SMTP setup is ``none`` (see smtp_problem), never a fallback."""
    if _env("ZA_SMTP_HOST"):
        return "none" if smtp_problem() else "smtp"
    if _development():
        return "outbox"
    return "none"


def deliverable() -> bool:
    return mode() != "none"


def outbox_dir():
    return DATA_DIR / "mail-outbox"


def _sender() -> str:
    return _env("ZA_MAIL_FROM") or "Zoiko Assure <no-reply@localhost>"


def send(message: Message) -> None:
    """Deliver `message` or raise MailUnavailable. SMTP failures raise it too (the caller rolls back and answers 503)."""
    how = mode()
    msg = EmailMessage()
    msg["From"] = _sender()
    msg["To"] = message.to
    msg["Subject"] = message.subject
    msg["Message-ID"] = make_msgid(domain="zoiko-assure.local")
    msg["Date"] = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    msg.set_content(message.text)
    if how == "outbox":
        folder = outbox_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = folder / f"{stamp}-{message.kind}-{sha256_hex(message.to)[:8]}.eml"
        path.write_bytes(bytes(msg))
        outbox_sent.append(message)
        del outbox_sent[:-50]
        log.info("Development mail outbox: %s written to %s (not sent)", message.kind, path)
        return
    if how == "none":
        problem = smtp_problem() if _env("ZA_SMTP_HOST") else "ZA_SMTP_HOST is not set"
        log.error("Email (%s) not sent: delivery is not configured (%s)", message.kind, problem)
        raise MailUnavailable(f"Email delivery is not configured ({problem})")
    host, port = _env("ZA_SMTP_HOST"), int(_env("ZA_SMTP_PORT", "587"))
    security = _env("ZA_SMTP_SECURITY", "starttls").lower()  # starttls, ssl, or none in development (smtp_problem)
    user, password = _env("ZA_SMTP_USERNAME"), os.environ.get("ZA_SMTP_PASSWORD", "")
    context = ssl.create_default_context()
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=15, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
        with server:
            if security == "starttls":
                server.starttls(context=context)
            if user:
                server.login(user, password)
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        log.error("Email (%s) to a %s address could not be sent: %s", message.kind,
                  message.to.rsplit("@", 1)[-1], type(e).__name__)
        raise MailUnavailable("The email could not be sent") from None
