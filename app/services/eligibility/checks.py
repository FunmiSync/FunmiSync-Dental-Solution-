"""The saved eligibility check: when one is made, how it is run, and what is kept of it.

One row per check (eligibility_checks). The rule for when is app.domain.check_timing (owner,
2026-12-15 and 2026-12-17): one paid check per visit, never two.

Who makes a check:
- FumiSync, by itself, once per visit and day (plan): for clinics that switched automatic checks
  on, a visit whose check has come due gets a row, and the worker asks.
- A person, for a visit (ask: "Check" and "Check again"): always asked of the insurer, at once.
  It is the visit's check from then on: FumiSync makes none of its own for that day.
- A person, for someone with no visit (quick_check, quick_check_typed: "Quick check").

Who a visit's check is about (patient_id): the patient the visit was for when it was asked. A
visit can be given to another patient (a booking that had not reached the dental system yet takes
the new one), and what an insurer said of the first says nothing of the second: a visit stands
only by the checks of the patient it is for now (is_about), and the new patient gets a check of
their own. The first one's check stays in the list of every check, under their name.

Which answer a visit stands by, whether FumiSync still owes it a check, and whether an earlier
answer may be a new check's answer are decided in one place, app.domain.check_standing: the
planning here, the worker here, the page, the bell and the morning email all ask it.

How one is run (run), by the worker:
1. Is it still wanted? A clinic that switched eligibility off, a visit cancelled, a visit moved
   to another day or given to another patient drops FumiSync's own check before anything is
   asked; the visit gets a new one when it comes due. A person's check follows the visit to its
   new day and its new patient. And is it still in time (check_timing.too_late)? A try that was
   put off, and comes up after the insurer would no longer be asked again (the worker was down
   meanwhile), ends as "not answering" without another question; FumiSync's own check of a visit
   that has started meanwhile is never asked.
2. The patient's insurance on file is read from the dental system (insurance.prepare). No dental
   plan: "no insurance on file". Something a person has to fix first (the insurer to choose, a
   policyholder missing): that finding, and nothing is asked.
3. FumiSync's own check counts an answer the insurer gave to the same question in the last two
   days (a Quick check before the visit was booked, the same patient's other visit): read for
   this visit's day, no second charge. A visit that had its own answer and then moved is asked
   for its new day, unless the insurer's own dates already cover it
   (check_standing.counted). A person's check always asks.
4. The insurer is asked once (checking.check). Nobody answering is asked again by itself for a
   visit (check_timing.retry_at), and the row stays due meanwhile; a Quick check is tried once.

"Paying themselves" (paying_themselves) is a person's word that a visit needs no check: FumiSync
makes none by itself for that visit afterwards, wherever it moves.

A visit's result that needs fixing rings the clinic team's bell, in the result's own commit, and
the notice leaves the bell when the visit no longer needs it (services.eligibility.notices).

What is kept: the result, its reason, the insurer's name and who holds the plan. No member ID, no
date of birth, no benefit. A keyed hash of the question says whether a later one is the same.
Nothing of a question or an answer is logged.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.domain import check_standing, check_timing, eligibility
from app.domain.appointment_status import SCHEDULED
from app.domain.eligibility import Finding, Outcome, Person, Question
from app.domain.errors import IntegrationError
from app.integrations.eligibility.ports import EligibilitySource
from app.integrations.practice.ports import CoverageOnFile
from app.integrations.practice.registry import practice_provider, reads_insurance
from app.models.entities import Appointments, ClinicEligibility, EligibilityCheck, Patients, RegisteredClinics
from app.security.encryption import hash_lookup
from app.services import clinic_time
from app.services.booking_rules import DATETIME_FORMAT
from app.services.eligibility import checking, insurance, insurers, notices, write_back
from app.services.errors import Conflict, NotFound

logger = logging.getLogger(__name__)

VISIT, QUICK = "visit", "quick"
DUE, DONE, DROPPED = check_standing.DUE, check_standing.DONE, check_standing.DROPPED
# Results that are not an insurer's finding.
NO_INSURANCE, SELF_PAY = check_standing.NO_INSURANCE, check_standing.SELF_PAY
# Why a check was dropped before anything was asked.
SWITCHED_OFF, BY_HAND, VISIT_OFF, VISIT_MOVED, PAYS_THEMSELVES, PATIENT_CHANGED, VISIT_STARTED = (
    "switched_off", "by_hand", "visit_off", "visit_moved", "pays_themselves", "patient_changed", "visit_started")
SELF, OTHER = "self", "other"   # who holds the plan, with the relationships in lower case

# A check taken by one worker is left to it this long; if that job dies, another takes it after.
# Longer than a check can take: the dental system's reads, then the insurer's two minutes.
ASKING_FOR = timedelta(minutes=10)
# How far ahead visits are read when planning. Only a bound for the query: check_timing.due
# decides, and the earliest it says is three days before (Friday, for a Monday's visit).
LOOK_AHEAD = timedelta(days=4)
BATCH = 20
# Seconds a person at a page waits for the insurer, when the check runs inside their own request.
WAITING_WITHIN = 60.0
NOT_ON = "Eligibility checks are not switched on for this clinic."

_DELAYED = Finding(Outcome.NO_ANSWER, eligibility.CHECK_DELAYED, retry=True)


@dataclass(frozen=True)
class Typed:
    """Someone who is not in the dental system yet, as a person typed them from the insurance
    card. policyholder: only when the plan is someone else's, with how the patient is related."""
    payer_id: str           # the insurer, as the clearinghouse knows it (chosen from its list)
    insurer: str            # its name, as it was shown to the person
    member_id: str
    patient: Person
    policyholder: Person | None = None
    relationship: str | None = None


@dataclass(frozen=True)
class _Taken:
    """A check one worker has taken, as plain values: nothing here reads the database again."""
    id: UUID
    clinic_id: UUID
    kind: str
    appointment_id: UUID | None
    patient_id: UUID | None
    patient_ref: int | None
    visit_on: date | None
    asked_by: UUID | None
    attempts: int
    first_tried_at: datetime
    reason: str | None      # what the last try ended with, when nobody answered it


def is_about(check, patient_id: UUID | None) -> bool:
    """Whether a visit's check says where the visit stands for the patient it is for now
    (domain.check_standing.is_about)."""
    return check_standing.is_about(check, patient_id)


async def settings_for(db, clinic_id: UUID) -> ClinicEligibility | None:
    # populate_existing: a person may have switched checks off since this session last looked.
    return await db.scalar(select(ClinicEligibility).where(ClinicEligibility.clinic_id == clinic_id)
                           .execution_options(populate_existing=True))


# ------------------------------------------------------------------ FumiSync's own checks

async def plan(db, *, now: datetime | None = None) -> int:
    """Give every visit whose own check has come due its row, for the clinics that switched
    automatic checks on. Returns how many. One clinic's trouble never stops the others'."""
    now = now or _now()
    switched_on = (await db.execute(
        select(RegisteredClinics, ClinicEligibility)
        .join(ClinicEligibility, ClinicEligibility.clinic_id == RegisteredClinics.id)
        .where(ClinicEligibility.enabled.is_(True), ClinicEligibility.automatic.is_(True),
               RegisteredClinics.is_disabled.is_(False))
        .execution_options(populate_existing=True))).all()
    # Plain values: a clinic whose planning fails is rolled back, and nothing read before a
    # rollback can be read from again.
    clinics = [(clinic.id, clinic.clinic_timezone, settings.check_hour) for clinic, settings in switched_on
               if reads_insurance(practice_provider(clinic))]
    planned = 0
    for clinic_id, tz_name, check_hour in clinics:
        try:
            planned += await _plan_clinic(db, clinic_id, tz_name, check_hour, now)
            await db.commit()
        except Exception as trouble:
            await db.rollback()
            logger.error("Could not plan a clinic's eligibility checks",
                         extra={"clinic_id": str(clinic_id), "error_type": type(trouble).__name__})
    return planned


async def _plan_clinic(db, clinic_id: UUID, tz_name: str | None, check_hour: int, now: datetime) -> int:
    wall = _wall(now, tz_name)
    today = wall.date()
    visits = (await db.execute(
        select(Appointments.id, Appointments.pat_id, Appointments.date, Appointments.booked_at)
        .where(Appointments.clinic_id == clinic_id, Appointments.status == SCHEDULED,
               Appointments.date >= today.isoformat(), Appointments.date <= (today + LOOK_AHEAD).isoformat(),
               Appointments.start_time > wall.strftime(DATETIME_FORMAT))  # not one already under way
        .order_by(Appointments.start_time))).all()
    if not visits:
        return 0
    earlier: dict[UUID, list] = {}
    for row in await db.execute(
            select(EligibilityCheck.appointment_id, EligibilityCheck.patient_id, EligibilityCheck.visit_on,
                   EligibilityCheck.asked_by, EligibilityCheck.own_turn, EligibilityCheck.state, EligibilityCheck.outcome,
                   EligibilityCheck.reason, EligibilityCheck.whose, EligibilityCheck.starts_on, EligibilityCheck.ends_on)
            .where(EligibilityCheck.appointment_id.in_([visit.id for visit in visits]),
                   EligibilityCheck.state != DROPPED)
            .order_by(EligibilityCheck.created_at, EligibilityCheck.id)):
        earlier.setdefault(row.appointment_id, []).append(row)
    planned = 0
    for visit in visits:
        day = _day(visit.date)
        had = earlier.get(visit.id, ())
        # Owed by the one rule the page reads a visit with (check_standing): what the page shows
        # as waiting for FumiSync's check is what gets one here.
        if day is None or not check_standing.standing(had, patient_id=visit.pat_id, day=day).owed:
            continue
        booked = _wall(_aware(visit.booked_at), tz_name) if visit.booked_at is not None else None
        if check_timing.due(day, booked, check_hour=check_hour) > wall:
            continue
        planned += await _added(db, EligibilityCheck(
            id=uuid4(), clinic_id=clinic_id, kind=VISIT, appointment_id=visit.id, patient_id=visit.pat_id,
            visit_on=day, own_turn=check_standing.own_turn(had, patient_id=visit.pat_id, day=day),
            state=DUE, due_at=now, created_at=now))
    return planned


async def _added(db, row: EligibilityCheck) -> bool:
    """Save a new check; False when the database refused it: another run made the visit's first."""
    try:
        async with db.begin_nested():
            db.add(row)
    except IntegrityError:
        return False
    return True


# ------------------------------------------------------------------ running the checks that are due

def _due(at: datetime):
    return [EligibilityCheck.state == DUE, EligibilityCheck.due_at <= at,
            or_(EligibilityCheck.asking_until.is_(None), EligibilityCheck.asking_until <= at)]


async def any_due(db, *, now: datetime | None = None) -> bool:
    return bool(await db.scalar(select(exists().where(*_due(now or _now())))))


async def run_due(db, *, until: float | None = None, limit: int | None = None, now: datetime | None = None,
                  source: EligibilitySource | None = None) -> dict:
    """Run the checks that are due: the ones a person asked for first, then the longest due.
    until: the time.monotonic() after which no new one is started. limit: how many at most
    (BATCH). Returns how many ended how, and whether more are due."""
    limit = limit or BATCH
    due = list((await db.scalars(select(EligibilityCheck.id).where(*_due(now or _now()))
                                 .order_by(EligibilityCheck.asked_by.is_(None), EligibilityCheck.due_at)
                                 .limit(limit + 1))).all())
    await db.commit()  # end the read: no transaction waits on a dental system or an insurer
    counts: dict[str, int] = {}
    started = 0
    for check_id in due[:limit]:
        if until is not None and time.monotonic() >= until:
            break
        started += 1
        became = await run(db, check_id, now=now, source=source)
        if became is not None:
            counts[became] = counts.get(became, 0) + 1
    return {**counts, "more_due": started < len(due)}


async def run(db, check_id: UUID, *, now: datetime | None = None, source: EligibilitySource | None = None) -> str | None:
    """Take one due check and see it through. Returns what became of it: "done", "dropped" or
    "later" (nobody answered: it is asked again); None when another worker has it. One check's
    trouble is never raised: it is tried again like an insurer that did not answer.

    now: a fixed clock, for tests. source: who is asked; FumiSync's clearinghouse unless named."""
    clock = (lambda: now) if now is not None else _now
    at = clock()
    # Taking it moves asking_until forward, so no other worker finds it due; the update that
    # matches counts the try, and its count is what the result is saved against.
    taken = await db.execute(update(EligibilityCheck).where(EligibilityCheck.id == check_id, *_due(at))
                             .values(asking_until=at + ASKING_FOR, attempts=EligibilityCheck.attempts + 1,
                                     first_tried_at=func.coalesce(EligibilityCheck.first_tried_at, at))
                             .execution_options(synchronize_session=False))
    await db.commit()
    if taken.rowcount != 1:
        return None
    row = (await db.execute(
        select(EligibilityCheck.clinic_id, EligibilityCheck.kind, EligibilityCheck.appointment_id,
               EligibilityCheck.patient_id, EligibilityCheck.patient_ref, EligibilityCheck.visit_on,
               EligibilityCheck.asked_by, EligibilityCheck.attempts, EligibilityCheck.first_tried_at,
               EligibilityCheck.reason)
        .where(EligibilityCheck.id == check_id))).one()
    check = _Taken(check_id, row.clinic_id, row.kind, row.appointment_id, row.patient_id, row.patient_ref,
                   row.visit_on, row.asked_by, row.attempts, _aware(row.first_tried_at), row.reason)
    try:
        became = await _work_out(db, check, at, clock, source)
    except Exception as trouble:
        await db.rollback()
        # The kind of failure only: nothing about a patient is ever logged.
        logger.error("An eligibility check could not be run",
                     extra={"check_id": str(check_id), "error_type": type(trouble).__name__})
        became = _again(check, _DELAYED, at=at, visit_starts=None)
    saved = await db.execute(update(EligibilityCheck)
                             .where(EligibilityCheck.id == check_id, EligibilityCheck.state == DUE,
                                    EligibilityCheck.attempts == check.attempts)
                             .values(**became).execution_options(synchronize_session=False))
    if saved.rowcount == 1:
        await _tell(db, check, became, at)
    await db.commit()
    if saved.rowcount != 1:
        # Dropped by a person meanwhile, or taken by another worker after ASKING_FOR: theirs stands.
        logger.warning("An eligibility check's result was not saved: the check had moved on",
                       extra={"check_id": str(check_id)})
        return None
    return "later" if became["state"] == DUE else became["state"]


async def _tell(db, check: _Taken, became: dict, at: datetime) -> None:
    """The bell follows a visit's result, in the result's own commit (notices): the team is told
    once when the visit needs fixing, and the notice is taken out when a later result says it no
    longer does, or the visit was cancelled or moved. A check still being asked changes nothing,
    and a Quick check rings nobody: who asked is looking at it. The bell's trouble is never the
    check's: the result is saved all the same."""
    if check.appointment_id is None or became["state"] == DUE:
        return
    try:
        async with db.begin_nested():
            if became["state"] == DONE and became["outcome"] in notices.NEEDS_FIXING:
                finding = Finding(Outcome(became["outcome"]), became["reason"],
                                  whose=became.get("whose") or eligibility.PATIENT,
                                  starts=became.get("starts_on"), ends=became.get("ends_on"))
                await notices.to_fix(db, check.clinic_id, check.appointment_id, finding=finding,
                                     insurer=became.get("insurer_name"), now=at)
            elif became["state"] == DONE or became["reason"] in (VISIT_OFF, VISIT_MOVED, PATIENT_CHANGED):
                await notices.clear(db, check.clinic_id, check.appointment_id)
    except Exception as trouble:
        logger.error("Could not update the bell after an eligibility check",
                     extra={"check_id": str(check.id), "error_type": type(trouble).__name__})


async def _work_out(db, check: _Taken, at: datetime, clock, source: EligibilitySource | None) -> dict:
    """What becomes of a check that was taken: the columns to save."""
    # populate_existing: read anew, with its connections. An earlier check's rollback in this
    # session leaves a clinic already read unreadable, and it may have been switched off since.
    clinic = await db.get(RegisteredClinics, check.clinic_id, populate_existing=True)
    settings = await settings_for(db, check.clinic_id)
    by_itself = check.asked_by is None
    if clinic is None or clinic.is_disabled or settings is None or not settings.enabled:
        return _dropped(SWITCHED_OFF)
    if by_itself and not settings.automatic:
        return _dropped(BY_HAND)
    today = _wall(at, clinic.clinic_timezone).date()
    patient_ref, visit_on, visit_starts, more = check.patient_ref, check.visit_on, None, {}
    if check.kind == VISIT:
        visit = (await db.execute(
            select(Appointments.status, Appointments.date, Appointments.start_time, Appointments.pat_id,
                   Patients.pat_num)
            .join(Patients, Patients.id == Appointments.pat_id)
            .where(Appointments.id == check.appointment_id, Appointments.clinic_id == check.clinic_id))).first()
        if visit is None or visit.status != SCHEDULED:
            return _dropped(VISIT_OFF)
        day = _day(visit.date)
        if day != check.visit_on:
            if by_itself or day is None:
                return _dropped(VISIT_MOVED)  # its new day gets a check of its own when that comes due
            visit_on = day                    # a person asked: their check follows the visit
            more["visit_on"] = day
        if visit.pat_id != check.patient_id:
            # The visit was given to another patient since this check was made.
            if by_itself:
                return _dropped(PATIENT_CHANGED)  # the patient it is for now gets a check of their own
            more["patient_id"] = visit.pat_id     # a person asked: their check is about who the visit is for
        visit_starts = _moment(visit.start_time, clinic.clinic_timezone)
        patient_ref = visit.pat_num
        # Is it still in time? Decided before anybody is asked: the worker may have been down
        # since this try was put off, and an insurer asked too late is paid for nothing.
        if check_timing.too_late(check.attempts, first_asked=check.first_tried_at, now=at, visit_starts=visit_starts):
            return _found(Finding(Outcome.NO_ANSWER, check.reason or eligibility.CHECK_DELAYED), at=at, **more)
        if by_itself and check.attempts == 1 and visit_starts is not None and visit_starts <= at:
            return _dropped(VISIT_STARTED)  # the patient is in the chair: FumiSync's own check comes too late
    if patient_ref is None:
        # The patient is not in the dental system yet: a booking still on its way there.
        return _again(check, _DELAYED, at=at, visit_starts=visit_starts, **more)
    try:
        prepared = await insurance.prepare(db, clinic, patient_ref, npi=settings.npi or "", visit_on=visit_on,
                                           reference=str(check.id), now=at, waiting=not by_itself)
    except LookupError:
        return _found(Finding(Outcome.NOT_CHECKED, eligibility.REQUEST_PROBLEM), at=at, **more)
    except IntegrationError as trouble:
        await db.rollback()
        logger.warning("Could not read the insurance on file for an eligibility check",
                       extra={"check_id": str(check.id), "error_type": type(trouble).__name__})
        return _again(check, _DELAYED, at=at, visit_starts=visit_starts, **more)
    if prepared.no_insurance:
        return _settled(NO_INSURANCE, None, at=at, **more)
    on_file = {**more, "insurer_name": prepared.insurer.strip()[:200] or None, "holder": _holder(prepared.coverage)}
    if prepared.finding is not None:
        return _found(prepared.finding, at=at, **on_file)
    question = prepared.question
    same = hash_lookup(check_timing.same_question(question))
    if by_itself:
        counted = await _answer_that_counts(db, check, same, day=visit_on or today, at=at,
                                            tz_name=clinic.clinic_timezone)
        if counted is not None:
            earlier, finding = counted
            return _found(finding, at=_aware(earlier.checked_at), counted_from=earlier.id, **on_file)
    await db.commit()  # what was looked up is kept, and no transaction waits on the insurer
    result = await checking.check(question, today=today, source=source)
    finding = result.finding
    asked = {"reference": result.reference[:64] or None, "charged": result.charged}
    if finding.retry:
        return _again(check, finding, at=clock(), visit_starts=visit_starts, **on_file, **asked)
    if finding.reason == eligibility.INSURER_UNREACHABLE and not result.asked:
        await _look_again(db, check, prepared.coverage)
    if result.answered and finding.outcome in eligibility.INSURER_SAID:
        asked["fingerprint"] = same
    answered_at = clock()
    if finding.outcome == Outcome.COVERED:
        # The day is owed to the clinic's dental system, saved with the result (write_back).
        asked.update(write_back.owed(clinic, settings, prepared.coverage, at=answered_at))
    return _found(finding, at=answered_at, **on_file, **asked)


async def _answer_that_counts(db, check: _Taken, same: str, *, day: date, at: datetime,
                              tz_name: str | None) -> tuple[EligibilityCheck, Finding] | None:
    """The newest answer an insurer gave this clinic to the same question, when it can be this
    check's answer too, with that answer read for this check's day; None when the insurer has to
    be asked. Recent enough (check_timing.counts), and about this day by the one rule the page
    reads a visit with (check_standing.counted): a visit that moved is not carried to its new day
    by the answer it had for the old one."""
    newest = await db.scalar(select(EligibilityCheck)
                             .where(EligibilityCheck.clinic_id == check.clinic_id, EligibilityCheck.fingerprint == same,
                                    EligibilityCheck.state == DONE)
                             .order_by(EligibilityCheck.checked_at.desc()).limit(1)
                             .execution_options(populate_existing=True))
    if newest is None or not check_timing.counts(_aware(newest.checked_at), at):
        return None
    # A Quick check is asked about the day it is made (the clinic's own).
    asked_for = newest.visit_on or _wall(_aware(newest.checked_at), tz_name).date()
    finding = check_standing.counted(finding_of(newest), asked_for=asked_for, day=day,
                                     first=not await _answered_before(db, check))
    return (newest, finding) if finding is not None else None


async def _answered_before(db, check: _Taken) -> bool:
    """Whether an insurer has already answered for this visit and the patient it is for: then it
    has moved, or is checked again, and is asked anew."""
    if check.appointment_id is None:
        return False
    return bool(await db.scalar(select(exists().where(
        EligibilityCheck.appointment_id == check.appointment_id, EligibilityCheck.patient_id == check.patient_id,
        EligibilityCheck.id != check.id, EligibilityCheck.state == DONE,
        EligibilityCheck.outcome.in_([outcome.value for outcome in eligibility.INSURER_SAID])))))


async def _look_again(db, check: _Taken, coverage: CoverageOnFile) -> None:
    """The clearinghouse refused the insurer FumiSync named for this carrier: which insurer the
    carrier is, is searched again, so the next check does not name the same one. Its trouble is
    not the check's."""
    try:
        row = await insurers.known(db, check.clinic_id, coverage.carrier_id) if coverage.carrier_id is not None else None
        if row is not None:
            await insurers.look_again(db, row)
    except IntegrationError as trouble:
        await db.rollback()
        logger.warning("Could not look a refused insurer up again",
                       extra={"check_id": str(check.id), "error_type": type(trouble).__name__})


# ------------------------------------------------------------------ what a person asks for

async def ask(db, clinic: RegisteredClinics, appointment_id: UUID, *, by: UUID,
              now: datetime | None = None) -> EligibilityCheck:
    """A person asked for a visit's check now ("Check", "Check again"). The insurer is always
    asked: they may have just fixed what the last answer was about. A check already waiting for
    this visit becomes theirs and is asked at once, instead of a second one beside it.

    Nothing is committed and nobody is asked here: the caller commits, then rings the worker."""
    at = now or _now()
    await switched_on(db, clinic)
    visit = await _visit(db, clinic, appointment_id)
    day = _day(visit.date)
    if visit.status != SCHEDULED or day is None:
        raise Conflict("This visit is no longer booked, so there is nothing to check.")
    if day < _wall(at, clinic.clinic_timezone).date():
        raise Conflict("This visit has already passed.")
    waiting = await _waiting(db, appointment_id)
    if waiting is None:
        new = EligibilityCheck(id=uuid4(), clinic_id=clinic.id, kind=VISIT, appointment_id=appointment_id,
                               patient_id=visit.pat_id, visit_on=day, asked_by=by, state=DUE, due_at=at, created_at=at)
        if await _added(db, new):
            return new
        waiting = await _waiting(db, appointment_id)  # another press got there first
        if waiting is None:
            raise Conflict("This visit is being checked already. Try again in a moment.")
    waiting.asked_by = by
    waiting.patient_id = visit.pat_id  # theirs now: it is about who the visit is for
    waiting.due_at = min(_aware(waiting.due_at), at)
    await db.flush()
    return waiting


async def paying_themselves(db, clinic: RegisteredClinics, appointment_id: UUID, *, by: UUID,
                            now: datetime | None = None) -> EligibilityCheck:
    """A person said the patient pays for this visit themselves: no check is needed. A check
    still waiting for the visit is dropped, and FumiSync makes none by itself for it afterwards.
    Nothing is committed here."""
    at = now or _now()
    visit = await _visit(db, clinic, appointment_id)
    waiting = await _waiting(db, appointment_id)
    if waiting is not None:
        for name, value in _dropped(PAYS_THEMSELVES).items():
            setattr(waiting, name, value)
        await db.flush()
    said = EligibilityCheck(id=uuid4(), clinic_id=clinic.id, kind=VISIT, appointment_id=appointment_id,
                            patient_id=visit.pat_id, visit_on=_day(visit.date), asked_by=by, created_at=at,
                            **_settled(SELF_PAY, None, at=at))
    db.add(said)
    await db.flush()
    await notices.clear(db, clinic.id, appointment_id)  # nothing is left to fix for this visit
    return said


async def quick_check(db, clinic: RegisteredClinics, patient_ref: int, *, name: str, by: UUID,
                      now: datetime | None = None) -> EligibilityCheck:
    """A Quick check of someone in the dental system who has no visit: their insurance is read
    from there, so nothing is typed. patient_ref: the dental system's own id for them; name: theirs,
    for the list of recent checks. The worker asks, once, about today.

    Nothing is committed here: the caller commits, then rings the worker."""
    at = now or _now()
    await switched_on(db, clinic)
    check = EligibilityCheck(id=uuid4(), clinic_id=clinic.id, kind=QUICK, patient_ref=patient_ref,
                             person_name=name.strip()[:200] or None, asked_by=by, state=DUE, due_at=at, created_at=at)
    db.add(check)
    await db.flush()
    return check


async def quick_check_typed(db, clinic: RegisteredClinics, typed: Typed, *, by: UUID, now: datetime | None = None,
                            source: EligibilitySource | None = None) -> EligibilityCheck:
    """A Quick check of someone who is not in the dental system yet, from what a person typed.

    Asked here, inside the person's own request, and only the result is saved: what was typed
    (the member ID, the date of birth) is never stored, not even while the insurer is asked. So
    it is tried once and waited for briefly; an insurer that does not answer is theirs to try
    again. Nothing is committed after the answer: the caller commits."""
    clock = (lambda: now) if now is not None else _now
    at = clock()
    settings = await switched_on(db, clinic)
    check_id, clinic_id, today = uuid4(), clinic.id, _wall(at, clinic.clinic_timezone).date()
    own_plan = typed.policyholder is None
    question = Question(payer_id=typed.payer_id, npi=settings.npi or "", member_id=typed.member_id,
                        policyholder=typed.patient if own_plan else typed.policyholder,
                        patient=None if own_plan else typed.patient,
                        relationship=None if own_plan else typed.relationship, reference=str(check_id))
    await db.commit()  # no transaction waits on the insurer
    result = await checking.check(question, today=today, within=WAITING_WITHIN, source=source)
    finding = result.finding
    said = result.answered and finding.outcome in eligibility.INSURER_SAID
    person = typed.patient
    check = EligibilityCheck(
        id=check_id, clinic_id=clinic_id, kind=QUICK, asked_by=by, created_at=at,
        person_name=f"{person.first_name.strip()} {person.last_name.strip()}".strip()[:200] or None,
        attempts=1 if result.asked else 0, first_tried_at=at if result.asked else None,
        insurer_name=typed.insurer.strip()[:200] or None,
        holder=SELF if own_plan else (typed.relationship or OTHER).lower(),
        reference=result.reference[:64] or None, charged=result.charged,
        fingerprint=hash_lookup(check_timing.same_question(question)) if said else None,
        **_found(finding, at=clock()))
    db.add(check)
    await db.flush()
    return check


async def switched_on(db, clinic: RegisteredClinics) -> ClinicEligibility:
    """The clinic's eligibility settings; Conflict while it is not switched on."""
    settings = await settings_for(db, clinic.id)
    if settings is None or not settings.enabled or not reads_insurance(practice_provider(clinic)):
        raise Conflict(NOT_ON)
    return settings


async def _visit(db, clinic: RegisteredClinics, appointment_id: UUID) -> Appointments:
    visit = await db.scalar(select(Appointments).where(Appointments.id == appointment_id,
                                                       Appointments.clinic_id == clinic.id))
    if visit is None:
        raise NotFound("This visit was not found.")
    return visit


async def _waiting(db, appointment_id: UUID) -> EligibilityCheck | None:
    """The visit's check that is still due, if one is (the database keeps it to one)."""
    # Read anew: the worker saves a check's result without going through this session's copy of it.
    return await db.scalar(select(EligibilityCheck).where(EligibilityCheck.appointment_id == appointment_id,
                                                          EligibilityCheck.state == DUE)
                           .execution_options(populate_existing=True))


# ------------------------------------------------------------------ what is saved

def _settled(outcome: str, reason: str | None, *, at: datetime, whose: str | None = None, starts: date | None = None,
             ends: date | None = None, **more) -> dict:
    return {"state": DONE, "due_at": None, "asking_until": None, "outcome": outcome, "reason": reason, "whose": whose,
            "starts_on": starts, "ends_on": ends, "checked_at": at, **more}


def _found(finding: Finding, *, at: datetime, **more) -> dict:
    whose = finding.whose if finding.outcome == Outcome.TO_FIX else None
    return _settled(finding.outcome.value, finding.reason, at=at, whose=whose, starts=finding.starts,
                    ends=finding.ends, **more)


def _again(check: _Taken, finding: Finding, *, at: datetime, visit_starts: datetime | None, **more) -> dict:
    """Nobody answered. A visit's check is asked again later, while that can still help
    (check_timing.retry_at), and stays due until then; anything else ends as it is."""
    again = None
    if check.kind == VISIT:
        again = check_timing.retry_at(check.attempts, first_asked=check.first_tried_at, now=at,
                                      visit_starts=visit_starts)
    if again is None:
        return _found(finding, at=at, **more)
    return {"state": DUE, "due_at": again, "asking_until": None, "outcome": finding.outcome.value,
            "reason": finding.reason, **more}


def _dropped(reason: str) -> dict:
    return {"state": DROPPED, "due_at": None, "asking_until": None, "outcome": None, "reason": reason}


def finding_of(check: EligibilityCheck) -> Finding:
    """A saved answer as the finding it was."""
    return check_standing.finding_of(check)


def _holder(coverage: CoverageOnFile | None) -> str | None:
    """Who holds the plan, seen from the patient: themselves, or how they are related to who does."""
    if coverage is None:
        return None
    if coverage.relationship is None:
        return SELF
    return str(coverage.relationship).lower()


# ------------------------------------------------------------------ time

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _wall(at: datetime, tz_name: str | None) -> datetime:
    """The clinic's own wall clock at this moment."""
    return at.astimezone(clinic_time.zone(tz_name)).replace(tzinfo=None)


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


def _moment(wall: str | None, tz_name: str | None) -> datetime | None:
    """A visit's start on the clinic's wall clock, as the moment it stands for; None when it
    cannot be told (a time the clinic's clocks skip, a timezone that is not one)."""
    try:
        return clinic_time.clinic_moment(datetime.strptime(wall or "", DATETIME_FORMAT), tz_name).astimezone(timezone.utc)
    except ValueError:
        return None
