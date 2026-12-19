"""Who hears that a visit's insurance needs fixing (owner's approved settings design, 2026-12-15).

A visit "needs fixing" when its check ended with something the clinic's team can act on before
the patient arrives: the insurer says not covered, could not match what was sent, or answered
without a yes or a no (app.domain.eligibility.NEEDS_FIXING). An insurer that is not answering,
no insurance on file, and FumiSync's own trouble are not: nothing the team does changes them.

The bell (ClinicEligibility.bell; on unless the team switched it off):
- Every member of the clinic's team gets one notice for the visit, saved in the same commit as
  the check's result (to_fix). It says when the visit is and what is wrong, never who the
  patient is: the Eligibility page shows that.
- A check that finds the same problem again adds nothing: one notice per visit.
- The notice leaves everyone's bell by itself (clear) when the visit is checked again and no
  longer needs fixing, when a person says the patient pays themselves, and when the visit is
  cancelled, has passed, or was given to another patient: what was wrong with the first one's
  insurance says nothing of the second's (clear_stale, at the worker's sweep).
- Whether a visit still needs fixing is read by the one rule the page reads it with
  (app.domain.check_standing), here and for the morning email.

The morning email (ClinicEligibility.morning_email; off unless the team switched it on):
- On a morning with something to fix, the clinic's managers get one email (morning_emails): how
  many visits of today and the next two days need fixing, by day. No patient and no insurer is
  named in it: an email leaves FumiSync.
- It goes once the morning's own checks have run, and an hour after the clinic's check time at
  the latest, so it holds what they found. Never after noon: a morning that was missed (the
  worker was down) is skipped, not sent in the afternoon. Each morning is decided once
  (ClinicEligibility.emailed_on).

Nothing here commits unless it says so: each change is saved with the caller's own work.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import delete, exists, or_, select, update

from app.config import settings as app_settings
from app.domain import check_standing, check_timing, eligibility
from app.domain.appointment_status import SCHEDULED
from app.domain.eligibility import Finding
from app.integrations.practice.registry import practice_system_name
from app.models.entities import (
    Appointments, ClinicEligibility, EligibilityCheck, RegisteredClinics, UserNotification,
)
from app.services import account_emails, clinic_time, sync_alerts
from app.services.booking_rules import DATETIME_FORMAT

logger = logging.getLogger(__name__)

KIND = "eligibility_to_fix"   # the bell notice (UserNotification.kind)
EMAIL = "eligibility_to_fix"  # the morning email (emails.messages)
NEEDS_FIXING = frozenset(outcome.value for outcome in eligibility.NEEDS_FIXING)
# The email covers today and this many days after: the days a visit's one check has run for.
DAYS_AHEAD = check_timing.AHEAD
# The morning's own checks are waited for this long after the clinic's check time, then the email goes.
WAIT_FOR_CHECKS = timedelta(hours=1)
NOON = 12
SEND_WITHIN = timedelta(hours=6)
# What of a check the one rule reads to say where its visit stands (domain.check_standing).
_STANDING_COLUMNS = (
    EligibilityCheck.appointment_id, EligibilityCheck.patient_id, EligibilityCheck.visit_on, EligibilityCheck.asked_by,
    EligibilityCheck.state, EligibilityCheck.outcome, EligibilityCheck.reason, EligibilityCheck.whose,
    EligibilityCheck.starts_on, EligibilityCheck.ends_on)


# ------------------------------------------------------------------ the bell

async def to_fix(db, clinic_id: UUID, appointment_id: UUID, *, finding: Finding, insurer: str | None,
                 now: datetime | None = None) -> bool:
    """A visit's check ended needing a fix: tell the clinic's team, once. Returns whether anyone
    was told now. Nobody is while the clinic has the bell or eligibility switched off, or when the
    bell already says the same about this visit."""
    # populate_existing: read anew. A rollback earlier in this session (a dental system that did
    # not answer) leaves a clinic already read unreadable.
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    chosen = await db.scalar(select(ClinicEligibility).where(ClinicEligibility.clinic_id == clinic_id)
                             .execution_options(populate_existing=True))
    visit = (await db.execute(select(Appointments.date, Appointments.start_time)
                              .where(Appointments.id == appointment_id, Appointments.clinic_id == clinic_id))).first()
    if clinic is None or chosen is None or not chosen.enabled or not chosen.bell or visit is None:
        await clear(db, clinic_id, appointment_id)
        return False
    today = clinic_time.local_today(clinic.clinic_timezone, at=now)
    words = eligibility.words(finding, insurer=insurer or "", system=practice_system_name(clinic),
                              visit_on=_day(visit.date), today=today)
    message = (f"A visit on {_when(visit.start_time, visit.date)} needs its insurance fixed before the patient "
               f"arrives: {words.headline}. The Eligibility page shows which patient, and what to do.")
    said = (await db.scalars(select(UserNotification.message).where(*_about(clinic_id, appointment_id)).limit(1))).first()
    if said == message:
        return False
    await clear(db, clinic_id, appointment_id)
    team = await sync_alerts.clinic_team(db, clinic)
    for user in team:
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=KIND, clinic_id=clinic_id, message=message,
                                subject_key=str(appointment_id)))
    return bool(team)


async def clear(db, clinic_id: UUID, appointment_id: UUID) -> int:
    """Take a visit's notice out of everyone's bell: it no longer needs fixing."""
    gone = await db.execute(delete(UserNotification).where(*_about(clinic_id, appointment_id))
                            .execution_options(synchronize_session=False))
    return gone.rowcount or 0


async def clear_clinic(db, clinic_id: UUID) -> int:
    """Take every such notice of a clinic out: its team switched the bell, or eligibility, off."""
    gone = await db.execute(delete(UserNotification)
                            .where(UserNotification.kind == KIND, UserNotification.clinic_id == clinic_id)
                            .execution_options(synchronize_session=False))
    return gone.rowcount or 0


async def clear_stale(db, *, now: datetime | None = None) -> int:
    """Take out the notices of visits that are no longer coming (cancelled, gone, or on a day
    that has passed on the clinic's own calendar), and of visits whose patient no longer needs
    a fix: the visit was given to another patient since the check that rang. Commits."""
    now = now or _now()
    about = (await db.execute(select(UserNotification.clinic_id, UserNotification.subject_key)
                              .where(UserNotification.kind == KIND, UserNotification.subject_key.is_not(None))
                              .distinct())).all()
    visits = {}
    for clinic_id, key in about:
        try:
            visits[UUID(key)] = (clinic_id, key)
        except ValueError:
            continue
    if not visits:
        return 0
    coming = {}
    for visit_id, patient_id, status, day, tz_name in await db.execute(
            select(Appointments.id, Appointments.pat_id, Appointments.status, Appointments.date,
                   RegisteredClinics.clinic_timezone)
            .join(RegisteredClinics, RegisteredClinics.id == Appointments.clinic_id)
            .where(Appointments.id.in_(list(visits)))):
        on = _day(day)
        if status == SCHEDULED and on is not None and on >= clinic_time.local_today(tz_name, at=now):
            coming[visit_id] = (patient_id, on)
    # A coming visit keeps its notice while it still needs fixing, by the answers it has (a check
    # being asked again changes nothing until it is answered). Every result clears or rings in
    # its own commit (checks._tell); a visit given to another patient, or a notice that trouble
    # with the bell left behind, gets here with a notice that is no longer true.
    still = set()
    if coming:
        answered: dict[UUID, list] = {}
        for check in await db.execute(
                select(*_STANDING_COLUMNS)
                .where(EligibilityCheck.appointment_id.in_(list(coming)), EligibilityCheck.state == "done")
                .order_by(EligibilityCheck.created_at, EligibilityCheck.id)):
            answered.setdefault(check.appointment_id, []).append(check)
        for visit_id, (patient_id, on) in coming.items():
            if check_standing.standing(answered.get(visit_id, ()), patient_id=patient_id, day=on).needs_fixing:
                still.add(visit_id)
    cleared = 0
    for visit_id, (clinic_id, key) in visits.items():
        if visit_id not in still:
            gone = await db.execute(delete(UserNotification)
                                    .where(UserNotification.kind == KIND, UserNotification.clinic_id == clinic_id,
                                           UserNotification.subject_key == key)
                                    .execution_options(synchronize_session=False))
            cleared += gone.rowcount or 0
    await db.commit()
    return cleared


def _about(clinic_id: UUID, appointment_id: UUID) -> tuple:
    return (UserNotification.kind == KIND, UserNotification.clinic_id == clinic_id,
            UserNotification.subject_key == str(appointment_id))


# ------------------------------------------------------------------ the morning email

async def morning_emails(db, *, now: datetime | None = None) -> int:
    """Decide this morning's email for every clinic that asked for one, and queue it where there
    is something to fix. Returns how many emails were queued; the caller rings the email worker.
    Commits clinic by clinic: one clinic's trouble never stops the others'."""
    now = now or _now()
    asked = (await db.execute(
        select(RegisteredClinics.id, RegisteredClinics.clinic_timezone, ClinicEligibility.check_hour,
               ClinicEligibility.emailed_on)
        .join(ClinicEligibility, ClinicEligibility.clinic_id == RegisteredClinics.id)
        .where(ClinicEligibility.enabled.is_(True), ClinicEligibility.morning_email.is_(True),
               RegisteredClinics.is_disabled.is_(False)))).all()
    await db.commit()
    queued = 0
    for clinic_id, tz_name, check_hour, emailed_on in asked:
        wall = now.astimezone(clinic_time.zone(tz_name)).replace(tzinfo=None)
        if emailed_on == wall.date() or not check_hour <= wall.hour < NOON:
            continue
        try:
            queued += await _morning_email(db, clinic_id, wall, check_hour, now)
            await db.commit()
        except Exception as trouble:
            await db.rollback()
            logger.error("Could not decide a clinic's morning eligibility email",
                         extra={"clinic_id": str(clinic_id), "error_type": type(trouble).__name__})
    return queued


async def _morning_email(db, clinic_id: UUID, wall: datetime, check_hour: int, now: datetime) -> int:
    today = wall.date()
    started = wall.replace(hour=check_hour, minute=0, second=0, microsecond=0)
    if wall < started + WAIT_FOR_CHECKS and await _own_checks_running(db, clinic_id, now):
        return 0  # the morning's checks are still being asked: the next sweep looks again
    # The morning is decided here, once: only the run whose update matches goes on.
    mine = await db.execute(update(ClinicEligibility)
                            .where(ClinicEligibility.clinic_id == clinic_id, ClinicEligibility.enabled.is_(True),
                                   ClinicEligibility.morning_email.is_(True),
                                   or_(ClinicEligibility.emailed_on.is_(None), ClinicEligibility.emailed_on < today))
                            .values(emailed_on=today).execution_options(synchronize_session=False))
    if mine.rowcount != 1:
        return 0
    by_day = await needing_a_fix(db, clinic_id, wall)
    total = sum(by_day.values())
    if not total:
        return 0  # only on days with something to fix
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    days = [[_day_words(day, today), count] for day, count in sorted(by_day.items())]
    link = f"{app_settings.frontend_base_url}/clinic/{clinic_id}/eligibility"
    sent = 0
    for user in await sync_alerts.clinic_managers(db, clinic):
        if user.email:
            # Worth reading this morning only: one not sent by the afternoon is dropped.
            await account_emails.queue(db, to=user.email, kind=EMAIL, replace_key=f"{EMAIL}:{clinic_id}",
                                       expires_at=now + SEND_WITHIN, data={
                                           "name": user.full_name or "there", "clinic": clinic.clinic_name,
                                           "practice_system": practice_system_name(clinic), "total": total,
                                           "days": days, "link": link})
            sent += 1
    return sent


async def needing_a_fix(db, clinic_id: UUID, wall: datetime) -> dict[date, int]:
    """How many of the clinic's coming visits need fixing, per day: those of today (not yet
    started) and the next DAYS_AHEAD days that the page lists under "Fix before they arrive": the
    same rule reads them (domain.check_standing). wall: the clinic's own clock now."""
    today = wall.date()
    visits = {visit_id: (_day(day), patient_id) for visit_id, patient_id, day in await db.execute(
        select(Appointments.id, Appointments.pat_id, Appointments.date)
        .where(Appointments.clinic_id == clinic_id, Appointments.status == SCHEDULED,
               Appointments.date >= today.isoformat(),
               Appointments.date <= (today + timedelta(days=DAYS_AHEAD)).isoformat(),
               Appointments.start_time > wall.strftime(DATETIME_FORMAT)))}
    if not visits:
        return {}
    had: dict[UUID, list] = {}
    for check in await db.execute(
            select(*_STANDING_COLUMNS)
            .where(EligibilityCheck.appointment_id.in_(list(visits)), EligibilityCheck.state != "dropped")
            .order_by(EligibilityCheck.created_at, EligibilityCheck.id)):
        had.setdefault(check.appointment_id, []).append(check)
    by_day: dict[date, int] = {}
    for visit_id, (day, patient_id) in visits.items():
        # As the page reads it: a visit being checked again is not counted until it is answered.
        if day is not None and check_standing.standing(had.get(visit_id, ()), patient_id=patient_id,
                                                       day=day).needs_fixing:
            by_day[day] = by_day.get(day, 0) + 1
    return by_day


async def _own_checks_running(db, clinic_id: UUID, now: datetime) -> bool:
    """Whether a check FumiSync made by itself for this clinic is due now and not answered yet."""
    return bool(await db.scalar(select(exists().where(
        EligibilityCheck.clinic_id == clinic_id, EligibilityCheck.state == "due",
        EligibilityCheck.asked_by.is_(None), EligibilityCheck.due_at <= now))))


# ------------------------------------------------------------------ words

def _when(start_time: str | None, day: str | None) -> str:
    """A visit's time as the clinic's team reads it, e.g. "16 Dec 08:30"; its day alone when the
    time cannot be read."""
    try:
        return f"{datetime.strptime(start_time or '', DATETIME_FORMAT):%d %b %H:%M}"
    except ValueError:
        on = _day(day)
        return f"{on:%d %b}" if on is not None else "a coming day"


def _day_words(day: date, today: date) -> str:
    name = {0: "Today", 1: "Tomorrow"}.get((day - today).days)
    return f"{name}, {day:%a} {day.day} {day:%b}" if name else f"{day:%a} {day.day} {day:%b}"


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)
