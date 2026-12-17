"""Alerts for CRM events that cannot reach OpenDental, and who hears about them.

A problem is announced once. Events with the same code and subject share one open
alert, so 50 events failing for one reason, or one event retried every hour, raise one
alert. A clinic alert emails the clinic's managers and notifies every team member in the
app. The emails are saved with the alert, one row per person (alert_emails), and sent by
their own job (services.alert_emails), so the line never waits on an email server; it also shows in the DSO clinic list and on the event's sync log. An
internal alert is for our team: it is logged as an error and listed by tools.sync_line.
An alert closes by itself when an event goes through and no other event is still waiting
on it: the cause is evidently fixed. Events in the dead queue do not hold it open; they are
our team's dead-queue alert, which closes once the clinic's dead queue is empty (replayed,
or replaced by newer changes). Until something goes through, an alert stays open.
"""
import logging
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import IntegrityError

from app.infrastructure import line_queue
from app.infrastructure.cache.dso_clinic_page_cache import invalidate_dso_clinic_list_cache
from app.models.entities import (
    AlertEmail, InboundEvent, RegisteredClinics, RoleAssignment, RoleType, ScopeType, SyncAlert, UserNotification, Users,
)
from app.security.rbac import on_clinic_team

logger = logging.getLogger(__name__)

CLINIC, INTERNAL = "clinic", "internal"
NOBODY_TO_EMAIL = "Nobody to email: no manager, admin or owner on the clinic's team"
DEAD_QUEUE = "dead_queue"
# Events in these statuses keep their alert open (the worker's waiting statuses).
STILL_WAITING = ("queued", "waiting", "retrying", "needs_attention", "processing")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def raise_alert(db, clinic: RegisteredClinics, *, audience: str, code: str, message: str,
                      subject: str = "") -> SyncAlert:
    """Open an alert for this problem, or return the one already open. Commits.

    Only a new clinic alert notifies the team and queues its managers' emails, in the same
    commit that saves it; the email job is rung after. If nobody manages the clinic then, a
    later sighting queues the emails for whoever does by that time."""
    alert, created, emails_queued = await _note(db, clinic, audience=audience, code=code, message=message,
                                                subject=subject)
    await db.commit()
    await _announce(clinic, alert, audience=audience, code=code, message=message, created=created,
                    emails_queued=emails_queued)
    return alert


async def note_internal(db, clinic: RegisteredClinics, *, code: str, message: str, subject: str = ""):
    """An alert for our team, opened (or seen again) in the caller's transaction, uncommitted: it is
    saved in the commit that saves what it reports, or neither is (review, 2026-12-16: a mark saved
    before its alert was raised, the alert then failing, was never raised again). Returns what to
    call once the caller has committed: the error logged and the clinic lists refreshed."""
    alert, created, _ = await _note(db, clinic, audience=INTERNAL, code=code, message=message, subject=subject)

    async def announce() -> None:
        await _announce(clinic, alert, audience=INTERNAL, code=code, message=message, created=created,
                        emails_queued=False)
    return announce


async def _note(db, clinic: RegisteredClinics, *, audience: str, code: str, message: str,
                subject: str) -> tuple[SyncAlert, bool, bool]:
    """The alert opened, or the one open seen again, uncommitted: (it, whether new, whether
    emails were queued)."""
    alert = await _open_alert(db, clinic.id, code, subject)
    if alert is None:
        alert = SyncAlert(id=uuid4(), clinic_id=clinic.id, audience=audience, code=code, subject_key=subject,
                          message=message)
        emails_queued = False
        try:
            # A savepoint: should another worker have opened this alert since the look above (the
            # partial unique index allows one open alert per problem), only this insert is undone.
            # A full rollback would also throw away the caller's unsaved work (an event's retry
            # count) and leave every loaded row expired.
            async with db.begin_nested():
                db.add(alert)
                if audience == CLINIC:
                    # Saved together. A worker stopping between them would leave an alert the
                    # team never hears of: the event's next try finds it open and tells no one.
                    await _notify_team(db, clinic, alert)
                    emails_queued = await _queue_emails(db, clinic, alert)
        except IntegrityError:
            alert = await _open_alert(db, clinic.id, code, subject)
        else:
            return alert, True, emails_queued
    alert.last_seen_at = _now()
    alert.message = message
    return alert, False, await _queue_emails_if_none(db, clinic, alert)


async def _announce(clinic: RegisteredClinics, alert: SyncAlert, *, audience: str, code: str, message: str,
                    created: bool, emails_queued: bool) -> None:
    """After the commit that saved the alert."""
    if created and audience == INTERNAL:
        logger.error("CRM events need our team", extra={"clinic_id": str(clinic.id), "code": code,
                                                        "alert_id": str(alert.id), "detail": message})
    if created:
        await _changed(clinic)
    if audience == CLINIC and emails_queued:
        await line_queue.ring_alert_emails()


async def resolve_alert(db, clinic: RegisteredClinics, alert: SyncAlert) -> None:
    if alert.resolved_at is None:
        alert.resolved_at = _now()
        # Fixed: an email not sent yet would only report a problem that is gone.
        await db.execute(update(AlertEmail).where(AlertEmail.alert_id == alert.id, AlertEmail.sent_at.is_(None))
                         .values(next_attempt_at=None))
        await db.commit()
        await _changed(clinic)


async def resolve_if_nothing_waits(db, clinic: RegisteredClinics, alert_id) -> None:
    """Close the alert when none of its events is still waiting."""
    if alert_id is None:
        return
    alert = await db.get(SyncAlert, alert_id)
    if alert is None or alert.resolved_at is not None:
        return
    waiting = await db.scalar(select(exists().where(
        InboundEvent.alert_id == alert_id, InboundEvent.processing_status.in_(STILL_WAITING))))
    if not waiting:
        await resolve_alert(db, clinic, alert)


async def resolve_dead_queue_if_empty(db, clinic: RegisteredClinics) -> None:
    """Close our team's dead-queue alert once none of the clinic's events is dead."""
    dead = await db.scalar(select(exists().where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.processing_status == "dead")))
    if not dead:
        await resolve_codes(db, clinic, (DEAD_QUEUE,))


async def resolve_codes(db, clinic: RegisteredClinics, codes) -> None:
    """Close the clinic's open alerts of these kinds, e.g. once OpenDental answers again."""
    for alert in (await db.scalars(select(SyncAlert).where(
            SyncAlert.clinic_id == clinic.id, SyncAlert.code.in_(codes), SyncAlert.resolved_at.is_(None)))).all():
        await resolve_alert(db, clinic, alert)


async def resolve_code_while(db, clinic: RegisteredClinics, code: str, still_true) -> bool:
    """Close the clinic's open alert of this kind only if still_true (an SQL condition) holds:
    checked and closed in one statement, so nothing can change in between. Commits when it
    closes one, and says whether it did. For tell_team's alerts, which email nobody: no alert
    email is cancelled here."""
    closed = await db.execute(update(SyncAlert).where(
        SyncAlert.clinic_id == clinic.id, SyncAlert.code == code, SyncAlert.resolved_at.is_(None), still_true)
        .values(resolved_at=_now()))
    if not closed.rowcount:
        return False
    await db.commit()
    await _changed(clinic)
    return True


async def open_clinic_alerts(db, clinic_ids) -> dict:
    """For the DSO clinic list: {clinic_id: (number of open clinic alerts, oldest message)}."""
    if not clinic_ids:
        return {}
    rows = (await db.execute(
        select(SyncAlert.clinic_id, SyncAlert.message, func.count().over(partition_by=SyncAlert.clinic_id))
        .where(SyncAlert.clinic_id.in_(clinic_ids), SyncAlert.audience == CLINIC, SyncAlert.resolved_at.is_(None))
        .order_by(SyncAlert.clinic_id, SyncAlert.created_at))).all()
    found = {}
    for clinic_id, message, count in rows:
        found.setdefault(clinic_id, (count, message))
    return found


# ------------------------------------------------------------------ who hears

async def open_alert(db, clinic: RegisteredClinics, code: str, subject: str = "") -> SyncAlert | None:
    """The clinic's open alert for this problem, or None."""
    return await _open_alert(db, clinic.id, code, subject)


async def _open_alert(db, clinic_id, code, subject) -> SyncAlert | None:
    return await db.scalar(select(SyncAlert).where(
        SyncAlert.clinic_id == clinic_id, SyncAlert.code == code, SyncAlert.subject_key == subject,
        SyncAlert.resolved_at.is_(None)).limit(1).execution_options(populate_existing=True))


async def tell_team(db, clinic: RegisteredClinics, *, code: str, message: str) -> SyncAlert:
    """A clinic alert for something a team member just did that the rest must act on (a new
    webhook secret to paste into the CRM): every team member is notified in the app; nobody is
    emailed, as the person who did it already knows. An open alert of this kind is closed
    first, as it is about something now out of date, so each one reaches everyone again.

    Added to the caller's transaction; the caller commits, so the alert is saved with the
    change it is about, or not at all."""
    await db.execute(update(SyncAlert).where(
        SyncAlert.clinic_id == clinic.id, SyncAlert.code == code, SyncAlert.resolved_at.is_(None))
        .values(resolved_at=_now()))
    alert = SyncAlert(id=uuid4(), clinic_id=clinic.id, audience=CLINIC, code=code, message=message)
    db.add(alert)
    await _notify_team(db, clinic, alert)
    return alert


async def clinic_team(db, clinic: RegisteredClinics) -> list[Users]:
    """Everyone on the clinic's team now (rbac.on_clinic_team: active roles, plus the owner of
    a stand-alone clinic); active users only. Each person once, however many roles they hold."""
    return list((await db.scalars(
        select(Users)
        .join(RegisteredClinics, RegisteredClinics.id == clinic.id)
        .where(Users.is_active.is_(True), on_clinic_team(Users.id))
        .order_by(Users.id))).all())


async def clinic_managers(db, clinic: RegisteredClinics) -> list[Users]:
    """Who is emailed: the clinic's managers; if it has none, its admins; else its owner, if
    the owner is on its team (a stand-alone clinic's owner is; a DSO clinic's is not)."""
    for role in (RoleType.MANAGER, RoleType.ADMIN):
        users = (await db.scalars(select(Users).join(RoleAssignment, RoleAssignment.user_id == Users.id).where(
            RoleAssignment.scope_type == ScopeType.CLINIC, RoleAssignment.clinic_id == clinic.id,
            RoleAssignment.role == role, RoleAssignment.is_active.is_(True), Users.is_active.is_(True)))).unique().all()
        if users:
            return list(users)
    return [user for user in await clinic_team(db, clinic) if user.id == clinic.owner_id]


async def _notify_team(db, clinic: RegisteredClinics, alert: SyncAlert) -> None:
    """One notification per team member, added to the alert's transaction; the caller saves."""
    for user in await clinic_team(db, clinic):
        db.add(UserNotification(id=uuid4(), user_id=user.id, alert_id=alert.id))


async def _queue_emails(db, clinic: RegisteredClinics, alert: SyncAlert) -> bool:
    """Queue an email to each of the clinic's managers (clinic_managers), added to the alert's
    transaction; the caller saves. Returns whether any was queued."""
    managers = await clinic_managers(db, clinic)
    if not managers:
        alert.email_error = NOBODY_TO_EMAIL
        return False
    for user in managers:
        db.add(AlertEmail(id=uuid4(), alert_id=alert.id, user_id=user.id, next_attempt_at=_now()))
    alert.email_error = None
    return True


async def _queue_emails_if_none(db, clinic: RegisteredClinics, alert: SyncAlert) -> bool:
    """A later sighting: queue the emails if nobody could be emailed before."""
    if alert.audience != CLINIC or await db.scalar(select(exists().where(AlertEmail.alert_id == alert.id))):
        return False
    try:
        async with db.begin_nested():
            return await _queue_emails(db, clinic, alert)
    except IntegrityError:
        return False  # another worker queued them a moment ago


async def _changed(clinic: RegisteredClinics) -> None:
    if clinic.dso_id:
        await invalidate_dso_clinic_list_cache(dso_id=clinic.dso_id)

