"""Emails to one person about their account or team: sign-up codes, password resets, invites,
new clinics. An outbox, as clinic alert emails are (services.alert_emails).

The API never sends one. It saves the email (queue) in the same commit as what the email is
about, so there is never a code without its email or an email without its invite, then rings
the worker (line_queue.ring_account_emails). The worker sends it (send_due). The recovery sweep
rings the worker again for a retry that comes due, or a ring Redis lost.

A failed delivery is tried again after 30 seconds, 1, 2, 5 and 15 minutes, then 1 and 3 hours,
while the email is still worth sending: each has a deadline (a code's own expiry, an invite's),
and one not sent by then is dropped. A newer email to the same person with the same
replace_key (a new code, a new invite to the same team) replaces one still waiting. Once sent,
replaced or dropped, its content (codes, invite links) is emptied; who, which message and when
are kept for 30 days.
"""
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import delete, select, update

from app.emails import messages
from app.infrastructure.email import EmailNotConfigured, send_email
from app.models.entities import OutboundEmail
from app.security.encryption import decode_json_secret, encrypt_json_secret
from app.services.clinic_health import as_utc

logger = logging.getLogger(__name__)

RETRY_AFTER = (timedelta(seconds=30), timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=5),
               timedelta(minutes=15), timedelta(hours=1), timedelta(hours=3))
# Email not set up yet uses no try; it is looked at again after this, until its deadline.
NOT_SET_UP_WAIT = timedelta(minutes=5)
# A claimed email is left to its sender this long; if that job dies, another takes it after.
SENDING_FOR = timedelta(minutes=2)
DEFAULT_DEADLINE = timedelta(days=2)
KEEP_FOR = timedelta(days=30)
BATCH = 20  # per job; the job rings again when more are due

REPLACED = "Replaced by a newer email"
TOO_LATE = "Not sent before its deadline"


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def queue(db, *, to: str, kind: str, data: dict, expires_at: datetime | None = None,
                replace_key: str | None = None) -> OutboundEmail:
    """Add the email to the caller's transaction; the caller commits, then rings the worker
    (line_queue.ring_account_emails). Raises KeyError for a message that does not exist."""
    messages.MESSAGES[kind]  # a typo fails here, in the request, not later in the worker
    now = _now()
    if replace_key is not None:
        await db.execute(update(OutboundEmail)
                         .where(OutboundEmail.to_email == to, OutboundEmail.replace_key == replace_key,
                                OutboundEmail.next_attempt_at.is_not(None))
                         .values(next_attempt_at=None, data=None, last_error=REPLACED)
                         .execution_options(synchronize_session=False))
    email = OutboundEmail(to_email=to, kind=kind, data=encrypt_json_secret(data), replace_key=replace_key,
                          expires_at=expires_at or now + DEFAULT_DEADLINE, next_attempt_at=now, attempts=0)
    db.add(email)
    return email


def _due(at: datetime):
    """Rows due now. A sent, replaced or dropped row has no next try, so it is never due."""
    return [OutboundEmail.next_attempt_at <= at]


async def any_due(db) -> bool:
    return await db.scalar(select(OutboundEmail.id).where(*_due(_now())).limit(1)) is not None


async def send_due(db, *, limit: int = BATCH) -> dict:
    """Send up to `limit` due emails, oldest first. Returns what happened, and whether more are due."""
    due = list((await db.scalars(select(OutboundEmail.id).where(*_due(_now()))
                                 .order_by(OutboundEmail.next_attempt_at).limit(limit + 1))).all())
    await db.commit()  # end the read: no transaction waits on the email server
    outcomes = {"sent": 0, "failed": 0, "dropped": 0}
    for email_id in due[:limit]:
        outcome = await _send_one(db, email_id)
        if outcome:
            outcomes[outcome] += 1
    return {**outcomes, "more_due": len(due) > limit}


async def _claim(db, email_id: UUID) -> bool:
    """Take the email for this job: moving its next try forward means no other job finds it
    due, and the one that moves it (the update that matches) counts the try."""
    at = _now()
    claimed = await db.execute(update(OutboundEmail).where(OutboundEmail.id == email_id, *_due(at))
                               .values(next_attempt_at=at + SENDING_FOR, attempts=OutboundEmail.attempts + 1)
                               .execution_options(synchronize_session=False))
    await db.commit()
    return claimed.rowcount == 1


async def _finish(db, email_id: UUID, **values) -> None:
    """Write how the try went, unless the email was replaced meanwhile: a replaced email stays
    replaced (its next try stays empty), whatever this try's outcome."""
    await db.execute(update(OutboundEmail)
                     .where(OutboundEmail.id == email_id, OutboundEmail.next_attempt_at.is_not(None))
                     .values(**values).execution_options(synchronize_session=False))
    await db.commit()


async def _send_one(db, email_id: UUID) -> str | None:
    if not await _claim(db, email_id):
        return None  # another job has it, or it is no longer due
    email = await db.get(OutboundEmail, email_id, populate_existing=True)
    kind, to, attempts, deadline = email.kind, email.to_email, email.attempts, as_utc(email.expires_at)
    log_extra = {"email_id": str(email_id), "kind": kind, "attempts": attempts}
    if deadline <= _now():
        await _finish(db, email_id, next_attempt_at=None, data=None, last_error=TOO_LATE)
        logger.warning("An account email was not sent before its deadline, and was dropped", extra=log_extra)
        return "dropped"
    try:
        message = messages.render(kind, decode_json_secret(email.data))
    except Exception as exc:  # a message this code cannot build: trying again would not help
        await _finish(db, email_id, next_attempt_at=None, data=None, last_error=f"Could not build the message: {exc!r}")
        logger.exception("Could not build an account email; it was dropped", extra=log_extra)
        return "dropped"
    await db.commit()  # no transaction waits on the email server

    try:
        await send_email(to=to, subject=message.subject, body=message.text, html=message.html,
                         attachments=message.attachments)
    except EmailNotConfigured as exc:
        # Nothing was sent: not a try.
        await _finish(db, email_id, attempts=attempts - 1, last_error=str(exc),
                      next_attempt_at=_now() + NOT_SET_UP_WAIT)
        return "failed"
    except Exception as exc:  # whatever the email server says, the next email still goes
        error = str(exc) or type(exc).__name__
        if attempts > len(RETRY_AFTER):
            await _finish(db, email_id, next_attempt_at=None, data=None, last_error=error)
            logger.error("Gave up sending an account email", extra={**log_extra, "error": error})
        else:
            await _finish(db, email_id, next_attempt_at=_now() + RETRY_AFTER[attempts - 1], last_error=error)
        return "failed"
    # Sent: whether or not it was replaced meanwhile, it went, and its content is emptied.
    await db.execute(update(OutboundEmail).where(OutboundEmail.id == email_id)
                     .values(sent_at=_now(), next_attempt_at=None, data=None, last_error=None)
                     .execution_options(synchronize_session=False))
    await db.commit()
    return "sent"


async def drop_old(db) -> int:
    """Forget emails finished (sent, replaced, dropped) more than KEEP_FOR ago. The sweep's."""
    result = await db.execute(delete(OutboundEmail).where(OutboundEmail.next_attempt_at.is_(None),
                                                          OutboundEmail.created_at < _now() - KEEP_FOR)
                              .execution_options(synchronize_session=False))
    await db.commit()
    return result.rowcount or 0
