"""Email sending utility.

Provides async email sending using stdlib smtplib wrapped with
asyncio.to_thread for non-blocking operation. Supports plain text
and HTML emails with optional Jinja2 template rendering.
"""

from __future__ import annotations

import asyncio
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.logging import get_logger

if TYPE_CHECKING:
    import jinja2

    from app.core.settings import Settings

_jinja2_env: jinja2.Environment | None = None


def mask_email(email_addr: str) -> str:
    """Mask an email address for logs and notices, keeping it non-identifying.

    Drops the local part entirely, a one-character prefix (e.g.
    "a***@example.com" for "a@example.com") still reproduces a short
    local part verbatim, so it keeps only the domain for debugging.

    Args:
        email_addr: Email address to mask.

    Returns:
        Masked form, e.g. "***@example.com".
    """
    _, _, domain = email_addr.partition("@")
    return f"***@{domain}" if domain else "***"


def _sanitize_error(error: Exception, email_addr: str) -> str:
    """Strip a plaintext email address out of an exception's message.

    SMTP failures (`SMTPRecipientsRefused`, etc.) commonly embed the
    recipient address verbatim in their message, so logging `str(error)`
    unmodified next to a masked `recipient` field would still leak the
    plaintext address through the error text.

    Args:
        error: The exception to render.
        email_addr: The plaintext address to scrub from the message.

    Returns:
        The exception's message with any occurrence of `email_addr`
        replaced by its masked form.
    """
    message = str(error)
    if email_addr:
        message = message.replace(email_addr, mask_email(email_addr))
    return message


def _get_jinja2_env() -> jinja2.Environment:
    """Return a cached Jinja2 environment, creating it on first call."""
    global _jinja2_env
    env = _jinja2_env
    if env is None:
        import jinja2 as _jinja2

        templates_dir = Path(__file__).parent.parent.parent / "templates" / "email"
        env = _jinja2.Environment(
            loader=_jinja2.FileSystemLoader(str(templates_dir)),
            autoescape=True,
        )
        _jinja2_env = env
    return env


logger = get_logger("email")


def _plain_text(html: str) -> str:
    """Turn a rendered email into its plain text part.

    Keeps a line per paragraph and heading, and the address of every link
    next to its text, so the message still works in a client that shows
    no HTML. The head and the hidden preheader are not part of it.

    Args:
        html: The rendered HTML body.

    Returns:
        The plain text body.
    """
    text = re.sub(r"(?is)<(head|style)\b.*?</\1>", "", html)
    text = re.sub(r'(?is)<div class="preheader".*?</div>', "", text)

    def link(match: re.Match[str]) -> str:
        address = match.group(1)
        label = re.sub(r"<[^>]+>", "", match.group(2)).strip()
        return address if label in ("", address) else f"{label}: {address}"

    text = re.sub(r'(?is)<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', link, text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|h[1-6]|tr|div)>", "\n", text)
    text = unescape(re.sub(r"<[^>]+>", "", text))

    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


async def send_email(
    to_email: str | list[str],
    subject: str,
    body: str,
    html: str | None = None,
    settings: Settings | None = None,
) -> None:
    """Send an email via SMTP.

    Uses asyncio.to_thread to run blocking SMTP calls without
    blocking the event loop.

    Args:
        to_email: Recipient or list of recipients
        subject: Email subject line
        body: Plain text body
        html: Optional HTML body (multipart alternative)
        settings: Settings instance (uses global if not provided)

    Raises:
        smtplib.SMTPException: On SMTP errors
    """
    if settings is None:
        from app.core.settings import settings as _settings

        settings = _settings

    recipients = [to_email] if isinstance(to_email, str) else to_email

    def _send_sync() -> None:
        message = MIMEMultipart("alternative")
        message["From"] = settings.SMTP_FROM_EMAIL
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject
        message.attach(MIMEText(body, "plain", "utf-8"))

        if html:
            message.attach(MIMEText(html, "html", "utf-8"))

        if settings.SMTP_USE_TLS:
            with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT) as server:
                server.starttls()
                if settings.SMTP_USER and settings.SMTP_PASSWORD:
                    server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
                server.send_message(message)
        else:
            with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT) as server:
                if settings.SMTP_USER and settings.SMTP_PASSWORD:
                    server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
                server.send_message(message)

    await asyncio.to_thread(_send_sync)
    logger.info("email_sent", to_count=len(recipients), subject=subject)


async def send_email_from_template(
    to_email: str | list[str],
    subject: str,
    template_name: str,
    context: dict | None = None,
    settings: Settings | None = None,
) -> None:
    """Send an email using a Jinja2 template for the HTML body.

    Templates are loaded from the `templates/email/` directory.
    The plain text body is auto-extracted from the HTML by stripping tags.

    Args:
        to_email: Recipient or list of recipients
        subject: Email subject line
        template_name: Template filename (e.g. 'welcome.html')
        context: Template variables
        settings: Settings instance

    Raises:
        jinja2.TemplateNotFound: If template does not exist
    """
    context = context or {}
    env = _get_jinja2_env()
    template = env.get_template(template_name)
    html_body = template.render(**context)
    plain_body = _plain_text(html_body)

    await send_email(
        to_email=to_email,
        subject=subject,
        body=plain_body,
        html=html_body,
        settings=settings,
    )


async def send_batch_emails(
    recipients: list[dict],
    subject: str,
    body: str,
    html: str | None = None,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Send an email to multiple recipients individually.

    Each recipient receives a separate email. Failures per recipient
    do not block the batch.

    Args:
        recipients: List of dicts with at least 'email' key, plus template vars
        subject: Email subject (may contain {var} placeholders)
        body: Plain text body (may contain {var} placeholders)
        html: Optional HTML body (may contain {var} placeholders)
        settings: Settings instance

    Returns:
        Dict with 'sent' and 'failed' counts
    """
    max_concurrent = 10
    semaphore = asyncio.Semaphore(max_concurrent)

    async def send_one(recipient: dict) -> bool:
        email_addr = recipient.get("email")
        if not email_addr:
            return False

        try:
            personalized_subject = subject.format(**recipient)
            personalized_body = body.format(**recipient)
            # Escaped for the HTML body only: a value is text, and a name
            # carrying markup would otherwise become part of the message.
            personalized_html = (
                html.format(
                    **{key: escape(str(value)) for key, value in recipient.items()}
                )
                if html
                else None
            )

            async with semaphore:
                await send_email(
                    to_email=email_addr,
                    subject=personalized_subject,
                    body=personalized_body,
                    html=personalized_html,
                    settings=settings,
                )

            return True
        except Exception as e:
            logger.error(
                "batch_email_failed",
                recipient=mask_email(str(email_addr)),
                error=_sanitize_error(e, str(email_addr)),
            )
            return False

    results = await asyncio.gather(
        *(send_one(recipient) for recipient in recipients),
        return_exceptions=True,
    )

    sent = 0
    failed = 0
    for result in results:
        if isinstance(result, Exception):
            failed += 1
            continue
        if result:
            sent += 1
        else:
            failed += 1

    logger.info("batch_email_complete", sent=sent, failed=failed)
    return {"sent": sent, "failed": failed}
