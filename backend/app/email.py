"""Email delivery abstraction with Resend primary backend and console fallback for dev."""

import logging
import os
from dataclasses import dataclass
from typing import Optional

import requests

logger = logging.getLogger(__name__)


@dataclass
class EmailConfig:
    provider: str = os.getenv("EMAIL_PROVIDER", "resend").lower()
    api_key: Optional[str] = os.getenv("RESEND_API_KEY") or os.getenv("SENDGRID_API_KEY")
    from_email: str = os.getenv("EMAIL_FROM", "login@kicksmtaanike.live")
    from_name: str = os.getenv("EMAIL_FROM_NAME", "Kicks Mtaani")
    dev_console_fallback: bool = os.getenv("EMAIL_DEV_CONSOLE", "true").lower() in ("1", "true", "yes")

    def __post_init__(self):
        if self.provider not in ("resend", "sendgrid", "console"):
            raise ValueError(f"Unknown EMAIL_PROVIDER: {self.provider}")


CONFIG = EmailConfig()


def send_magic_link(email: str, token: str, ttl_minutes: int = 15) -> bool:
    """Send a magic-link sign-in email. Returns True on success (or dev fallback)."""
    link = f"https://kicksmtaanike.live/account.html#token={token}"
    subject = "Your Kicks Mtaani sign-in link"
    text = (
        f"Hello,\n\n"
        f"Click the link below to sign in to Kicks Mtaani:\n\n"
        f"{link}\n\n"
        f"This link expires in {ttl_minutes} minutes and can only be used once.\n"
        f"If you didn't request this, you can safely ignore this email.\n\n"
        f"— Kicks Mtaani"
    )
    html = f"""\
<!doctype html>
<html>
  <body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;line-height:1.6;color:#18181b;max-width:600px;margin:0 auto;padding:24px;">
    <p>Hello,</p>
    <p>Click the button below to sign in to <strong>Kicks Mtaani</strong>:</p>
    <p style="text-align:center;margin:32px 0;">
      <a href="{link}" style="display:inline-block;background:#000;color:#fff;padding:14px 28px;text-decoration:none;font-weight:600;border-radius:4px;">
        Sign in to Kicks Mtaani
      </a>
    </p>
    <p style="color:#71717a;font-size:14px;">
      This link expires in <strong>{ttl_minutes} minutes</strong> and can only be used once.<br>
      If you didn't request this, you can safely ignore this email.
    </p>
    <hr style="border:none;border-top:1px solid #e4e4e7;margin:24px 0;">
    <p style="color:#71717a;font-size:12px;">— Kicks Mtaani</p>
  </body>
</html>
"""

    if CONFIG.provider == "console" or (CONFIG.dev_console_fallback and not CONFIG.api_key):
        masked = token[:4] + "…" + token[-4:]
        logger.warning(
            "DEV EMAIL FALLBACK — magic link for %s (token %s): %s",
            email, masked, link
        )
        return True

    if CONFIG.provider == "resend":
        return _send_via_resend(email, subject, text, html)
    if CONFIG.provider == "sendgrid":
        return _send_via_sendgrid(email, subject, text, html)

    logger.error("No email provider configured for %s", email)
    return False


def _send_via_resend(to_email: str, subject: str, text: str, html: str) -> bool:
    if not CONFIG.api_key:
        logger.error("RESEND_API_KEY not set")
        return False
    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {CONFIG.api_key}", "Content-Type": "application/json"},
            json={
                "from": f"{CONFIG.from_name} <{CONFIG.from_email}>",
                "to": [to_email],
                "subject": subject,
                "text": text,
                "html": html,
            },
            timeout=15,
        )
        resp.raise_for_status()
        logger.info("Resend email sent to %s (id: %s)", to_email, resp.json().get("id"))
        return True
    except Exception as e:
        logger.exception("Resend send failed for %s: %s", to_email, e)
        return False


def _send_via_sendgrid(to_email: str, subject: str, text: str, html: str) -> bool:
    if not CONFIG.api_key:
        logger.error("SENDGRID_API_KEY not set")
        return False
    try:
        resp = requests.post(
            "https://api.sendgrid.com/v3/mail/send",
            headers={"Authorization": f"Bearer {CONFIG.api_key}", "Content-Type": "application/json"},
            json={
                "personalizations": [{"to": [{"email": to_email}], "subject": subject}],
                "from": {"email": CONFIG.from_email, "name": CONFIG.from_name},
                "content": [
                    {"type": "text/plain", "value": text},
                    {"type": "text/html", "value": html},
                ],
            },
            timeout=15,
        )
        resp.raise_for_status()
        logger.info("SendGrid email sent to %s", to_email)
        return True
    except Exception as e:
        logger.exception("SendGrid send failed for %s: %s", to_email, e)
        return False


# Test backend for unit tests (captures instead of sending)
_CAPTURED_EMAILS: list[dict] = []


def _test_capture_clear():
    _CAPTURED_EMAILS.clear()


def _test_capture_pop() -> Optional[dict]:
    return _CAPTURED_EMAILS.pop() if _CAPTURED_EMAILS else None


def _test_send_magic_link(email: str, token: str, ttl_minutes: int = 15) -> bool:
    _CAPTURED_EMAILS.append({"email": email, "token": token, "ttl_minutes": ttl_minutes})
    return True


def get_email_backend():
    """Returns the active send function (switched to test capture when EMAIL_PROVIDER=test)."""
    if CONFIG.provider == "test":
        return _test_send_magic_link
    return send_magic_link
