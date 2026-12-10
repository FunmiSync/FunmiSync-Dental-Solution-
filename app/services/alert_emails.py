"""Sending the clinic managers' emails about sync alerts: the email job's work.

When a clinic alert opens, sync_alerts saves one row per manager (alert_emails) in the same
commit as the alert, and rings this job. Each row is sent on its own: a delivery that fails is
tried again after 5 minutes, 30 minutes, 2 hours, 6 hours and 12 hours, then given up (our
team hears through the logs), while the managers who already have it are never emailed again.

It runs as its own job, never in a clinic's line, so a slow email server holds up no booking;
the recovery sweep rings it again for retries that come due, or for a ring Redis lost. Email
that is not set up yet uses no try: it is looked at again every hour while the alert is open.
Alert emails switched off (ALERT_EMAILS_ENABLED, off unless set) count as not set up: SMTP can
be set up for sign-up codes and invites without clinic alerts going out.
An email still unsent when its alert closes is dropped (sync_alerts.resolve_alert), and so is
one whose person no longer manages the clinic.
"""
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import exists, select, update

from app.config import settings
from app.infrastructure.email import EmailNotConfigured, send_email
from app.integrations.crm.registry import crm_name
from app.integrations.practice.registry import practice_system_name
from app.models.entities import AlertEmail, RegisteredClinics, SyncAlert
from app.services import sync_alerts
from app.services.clinic_health import as_utc

logger = logging.getLogger(__name__)

RETRY_AFTER = (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=6),
               timedelta(hours=12))
NOT_SET_UP_WAIT = timedelta(hours=1)
SWITCHED_OFF = "Alert emails are switched off: ALERT_EMAILS_ENABLED is not true"
# A claimed email is left to its sender this long; if that job dies, another takes it after.
SENDING_FOR = timedelta(minutes=5)
BATCH = 20  # per job; the job rings again when more are due


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _due(at: datetime):
    """Rows due now, of alerts still open. A sent row has no next try, so it is never due."""
    return [AlertEmail.next_attempt_at <= at,
            exists().where(SyncAlert.id == AlertEmail.alert_id, SyncAlert.resolved_at.is_(None))]


async def any_due(db) -> bool:
    return bool(await db.scalar(select(exists().where(*_due(_now())))))


async def send_due(db, *, limit: int = BATCH) -> dict:
    """Send up to `limit` due emails, oldest first. Returns what happened, and whether more are due."""
    due = list((await db.scalars(select(AlertEmail.id).where(*_due(_now()))
                                 .order_by(AlertEmail.next_attempt_at).limit(limit + 1))).all())
    await db.commit()  # end the read: no transaction waits on the email server
    outcomes = {"sent": 0, "failed": 0, "skipped": 0}
    for email_id in due[:limit]:
        outcome = await _send_one(db, email_id)
        if outcome:
            outcomes[outcome] += 1
    return {**outcomes, "more_due": len(due) > limit}


async def _claim(db, email_id: UUID) -> bool:
    """Take the email for this job: moving its next try forward means no other job finds it
    due, and the one that moves it (the update that matches) counts the try."""
    at = _now()
    claimed = await db.execute(update(AlertEmail).where(AlertEmail.id == email_id, *_due(at))
                               .values(next_attempt_at=at + SENDING_FOR, attempts=AlertEmail.attempts + 1))
    await db.commit()
    return claimed.rowcount == 1


async def _send_one(db, email_id: UUID) -> str | None:
    if not await _claim(db, email_id):
        return None  # another job has it, or it is no longer due
    email = await db.get(AlertEmail, email_id, populate_existing=True)
    alert = await db.get(SyncAlert, email.alert_id, populate_existing=True)
    clinic = await db.get(RegisteredClinics, alert.clinic_id)
    recipient = next((user for user in await sync_alerts.clinic_managers(db, clinic) if user.id == email.user_id), None)
    if recipient is None:
        await db.delete(email)  # no longer theirs to hear: nothing to send
        await db.flush()  # so the summary below no longer counts it
        await _summarise(db, alert)
        await db.commit()
        return "skipped"
    to, subject, body = recipient.email, _subject(clinic), _body(alert, clinic)
    await db.commit()  # no transaction waits on the email server

    try:
        if not settings.alert_emails_enabled:
            raise EmailNotConfigured(SWITCHED_OFF)
        await send_email(to=to, subject=subject, body=body)
    except EmailNotConfigured as exc:
        email.attempts -= 1  # nothing was sent: not a try
        email.last_error = str(exc)
        email.next_attempt_at = _now() + NOT_SET_UP_WAIT
        outcome = "failed"
    except Exception as exc:  # whatever the email server says, the next email still goes
        email.last_error = str(exc) or type(exc).__name__
        if email.attempts > len(RETRY_AFTER):
            email.next_attempt_at = None
            logger.error("Gave up emailing a clinic manager about a sync alert",
                         extra={"clinic_id": str(clinic.id), "alert_id": str(alert.id), "user_id": str(email.user_id),
                                "attempts": email.attempts, "error": email.last_error})
        else:
            email.next_attempt_at = _now() + RETRY_AFTER[email.attempts - 1]
        outcome = "failed"
    else:
        email.sent_at, email.next_attempt_at, email.last_error = _now(), None, None
        outcome = "sent"
    await _summarise(db, alert)
    await db.commit()
    return outcome


async def _summarise(db, alert: SyncAlert) -> None:
    """The alert's own emailed_at and email_error, as tools.sync_line shows them: emailed once
    everyone queued has it; otherwise the errors of those still waiting."""
    rows = (await db.scalars(select(AlertEmail).where(AlertEmail.alert_id == alert.id))).all()
    waiting = [row for row in rows if row.sent_at is None]
    alert.emailed_at = max(as_utc(row.sent_at) for row in rows) if rows and not waiting else None
    errors = sorted({row.last_error for row in waiting if row.last_error})
    alert.email_error = "; ".join(errors) or (None if rows else sync_alerts.NOBODY_TO_EMAIL)


def _subject(clinic: RegisteredClinics) -> str:
    return (f"Action needed: {crm_name(clinic.crm_type)} changes for {clinic.clinic_name} are not reaching "
            f"{practice_system_name(clinic)}")


def _body(alert: SyncAlert, clinic: RegisteredClinics) -> str:
    return (f"{alert.message}\n\n"
            f"Every change waiting for this is kept, and sent to {practice_system_name(clinic)} automatically once "
            "it is fixed.\n\n"
            f"Open FunmiSync: {settings.frontend_base_url}\n")
