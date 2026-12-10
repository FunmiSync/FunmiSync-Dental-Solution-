"""Send email through any provider's SMTP server (settings.smtp_*).

Only the worker calls this (services.account_emails, services.alert_emails): the API saves an
email in an outbox table and the worker sends it, so no request waits on the email server.
"""
import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

from app.config import settings


class EmailNotConfigured(RuntimeError):
    pass


def sender() -> str | None:
    return settings.email_from or settings.alert_email_from


def email_configured() -> bool:
    return bool(settings.smtp_host and sender())


def build_message(*, to: str, subject: str, body: str, html: str | None = None,
                  reply_to: str | None = None, attachments=()) -> EmailMessage:
    """The plain text always, and the HTML as its alternative when there is one: the reader's
    email app shows the HTML, or the text when it cannot. attachments: files sent with it
    (emails.messages.Attachment: filename, content_type, data), e.g. a receipt's PDF."""
    message = EmailMessage()
    message["From"] = sender()
    message["To"] = to
    message["Subject"] = subject
    reply_to = reply_to or settings.email_reply_to
    if reply_to:
        message["Reply-To"] = reply_to
    # An id on our own domain (not this computer's name), as mail filters expect.
    message["Message-ID"] = make_msgid(domain=parseaddr(sender() or "")[1].rpartition("@")[2] or None)
    message.set_content(body)
    if html is not None:
        message.add_alternative(html, subtype="html")
    for attachment in attachments:
        maintype, _, subtype = attachment.content_type.partition("/")
        message.add_attachment(attachment.data, maintype=maintype, subtype=subtype, filename=attachment.filename)
    return message


def _send(message: EmailMessage) -> None:
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=15, context=context)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15)
    with server:
        if settings.smtp_port != 465:
            server.starttls(context=context)
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password or "")
        server.send_message(message)


async def send_email(*, to: str, subject: str, body: str, html: str | None = None,
                     reply_to: str | None = None, attachments=()) -> None:
    """One recipient per message, so colleagues' addresses are not shared. SMTP is
    blocking, so it runs in a thread and never freezes the event loop."""
    if not email_configured():
        raise EmailNotConfigured("Email is not set up: SMTP_HOST and EMAIL_FROM are empty")
    message = build_message(to=to, subject=subject, body=body, html=html, reply_to=reply_to,
                            attachments=attachments)
    await asyncio.to_thread(_send, message)
