"""Telling the dental system a patient's coverage was verified (eligibility, step 6).

When an insurer confirms a patient's coverage, FumiSync writes that day to the patient's plan in
the clinic's dental system, so its front desk reads it there without opening FumiSync (owner's
approved settings design, 2026-12-15: "Write the result to the dental system"). In Open Dental it
is "Eligibility Last Verified" on the plan.

What is written, and when:
- Only "covered", as the insurer itself just answered it. To whoever reads the date it says "this
  patient's coverage was checked and is fine", so nothing else earns it: not a plan the insurer
  says is inactive, not a question it could not answer. An answer counted from an earlier check
  wrote its day then.
- Only where FumiSync can (PracticeVerification: Open Dental today), and while the clinic's switch
  is on (clinic_eligibility.write_back, on by default).
- The day the insurer answered, on the clinic's own calendar.
- Never a day older than one already known for the same plan: a write that was put off (the
  dental system did not answer) is left unwritten once the plan was verified again since. The
  newer day is the one to stand there, whichever write comes up first.
- One write at a time for a plan, across workers (review, 2026-12-19). Two days of one plan are
  never on their way to the dental system together, where the older could arrive last: a worker
  that finds the plan being written waits its turn (PLAN_BUSY_FOR), and looks again at which day
  is the newest once it has it. The plan is the dental database's: clinics of a DSO that share
  one database are one plan's writers together.
- And where an older day may still have arrived last, the newest is sent once more
  (_newest_day_again): an older day whose earlier try was never answered (the request may have
  reached the dental system late), or one that was on its way while a newer day was written.

How:
1. checks.run saves the check's result and, with it, that the day is owed (owed()). One commit: a
   result is never saved without what it owes.
2. The eligibility job writes what is owed, after the checks it ran (write_due()). The dental
   system is never asked inside a database transaction, and never in the way of a result.
3. A dental system that does not answer is tried again after RETRY_AFTER, then left alone
   (not_written, and logged for our team). One that refuses (it no longer has that plan) is not
   tried again.

Nothing about a patient is logged: the check's id and the kind of failure only.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import exists, or_, select, update

from app.domain.errors import RequestRefused
from app.infrastructure import work_lock
from app.integrations.practice.ports import CoverageOnFile, PracticeVerification
from app.integrations.practice.registry import practice_provider, practice_system_for, writes_verification
from app.models.entities import ClinicEligibility, Dso, EligibilityCheck, RegisteredClinics, shared_database_of
from app.services import clinic_time

logger = logging.getLogger(__name__)

OWED, WRITTEN, NOT_WRITTEN = "owed", "written", "not_written"
# How long after each failed try the next one comes; after the last, the day is left unwritten.
RETRY_AFTER = (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=6))
# One worker's hold on a write: longer than the dental system's slowest answer, so no other
# worker writes the same day beside it; a worker that died is followed after this long.
WRITING_FOR = timedelta(minutes=2)
# Another worker is writing a day to the same plan: this one looks again after this long. A wait,
# not a failed try: it uses up none of the retries.
PLAN_BUSY_FOR = timedelta(seconds=30)
BATCH = 50


class _PlanBusy(Exception):
    """Another worker is writing a day to the same plan right now."""


def owed(clinic: RegisteredClinics, settings: ClinicEligibility | None, coverage: CoverageOnFile | None, *,
         at: datetime) -> dict:
    """The columns that mark a covered check's day as owed to the dental system, to save with the
    result; {} when nothing is owed: the clinic switched it off, its system cannot be written to,
    or the question was about no plan on file."""
    if settings is None or not settings.write_back or coverage is None \
            or not writes_verification(practice_provider(clinic)):
        return {}
    return {"coverage_ref": coverage.coverage_id, "write_back": OWED, "write_due_at": at, "write_tries": 0}


def _due(at: datetime) -> list:
    return [EligibilityCheck.write_back == OWED, EligibilityCheck.write_due_at <= at]


async def any_due(db, *, now: datetime | None = None) -> bool:
    return bool(await db.scalar(select(exists().where(*_due(now or _now())))))


async def write_due(db, *, until: float | None = None, limit: int | None = None, now: datetime | None = None) -> dict:
    """Write the days that are owed now, the longest owed first. until: the time.monotonic() after
    which no new one is started. Returns how many ended how, and whether more are due."""
    limit = limit or BATCH
    due = list((await db.scalars(select(EligibilityCheck.id).where(*_due(now or _now()))
                                 .order_by(EligibilityCheck.write_due_at).limit(limit + 1))).all())
    await db.commit()  # end the read: no transaction waits on a dental system
    counts: dict[str, int] = {}
    started = 0
    for check_id in due[:limit]:
        if until is not None and time.monotonic() >= until:
            break
        started += 1
        became = await write(db, check_id, now=now)
        if became is not None:
            counts[became] = counts.get(became, 0) + 1
    return {**counts, "more_due": started < len(due)}


async def write(db, check_id: UUID, *, now: datetime | None = None) -> str | None:
    """Write one owed day. Returns "written", "not_written" or "later" (the dental system did not
    answer: it is tried again); None when another worker has it. Its trouble is never raised."""
    at = now or _now()
    # Taking it moves write_due_at forward, so no other worker finds it due; the update that
    # matches counts the try, and its count is what the outcome is saved against.
    taken = await db.execute(update(EligibilityCheck).where(EligibilityCheck.id == check_id, *_due(at))
                             .values(write_due_at=at + WRITING_FOR, write_tries=EligibilityCheck.write_tries + 1)
                             .execution_options(synchronize_session=False))
    await db.commit()
    if taken.rowcount != 1:
        return None
    row = (await db.execute(select(EligibilityCheck.id, EligibilityCheck.clinic_id, EligibilityCheck.coverage_ref,
                                   EligibilityCheck.checked_at, EligibilityCheck.write_tries)
                            .where(EligibilityCheck.id == check_id))).one()
    try:
        became = await _write(db, check_id, row, at)
    except Exception as trouble:
        await db.rollback()
        became = _again(row.write_tries, at)
        log = logger.warning if became["write_back"] == OWED else logger.error
        log("Could not write the day a coverage was verified to the dental system",
            extra={"check_id": str(check_id), "error_type": type(trouble).__name__, "tries": row.write_tries})
    # Saved only over the try it belongs to: a worker that took the write after WRITING_FOR keeps its own.
    saved = await db.execute(update(EligibilityCheck)
                             .where(EligibilityCheck.id == check_id, EligibilityCheck.write_back == OWED,
                                    EligibilityCheck.write_tries == row.write_tries)
                             .values(**became).execution_options(synchronize_session=False))
    await db.commit()
    if saved.rowcount != 1:
        return None
    return "later" if became["write_back"] == OWED else became["write_back"]


async def _write(db, check_id: UUID, row, at: datetime) -> dict:
    # populate_existing: read anew, with its connections. An earlier write's rollback in this
    # session leaves a clinic already read unreadable, and it may have been switched off since.
    clinic = await db.get(RegisteredClinics, row.clinic_id, populate_existing=True)
    chosen = await db.scalar(select(ClinicEligibility).where(ClinicEligibility.clinic_id == row.clinic_id)
                             .execution_options(populate_existing=True))
    if clinic is None or clinic.is_disabled or chosen is None or not chosen.enabled or not chosen.write_back:
        return _left()  # no longer wanted: the clinic, eligibility or the writing was switched off since
    try:
        system = practice_system_for(clinic)
    except LookupError:
        return _left()
    if not isinstance(system, PracticeVerification):
        return _left()
    try:
        async with work_lock.alone(db, _plan_lock(clinic, row.coverage_ref), busy=_PlanBusy):
            return await _write_alone(db, check_id, row, at, clinic, system)
    except _PlanBusy:
        # Another worker has a day of this plan on its way. Whichever day that is, this one goes
        # after it has landed, and only if it is still the newest.
        return {"write_back": OWED, "write_due_at": at + PLAN_BUSY_FOR, "write_tries": row.write_tries - 1}


async def _write_alone(db, check_id: UUID, row, at: datetime, clinic: RegisteredClinics,
                       system: PracticeVerification) -> dict:
    """Write the day, as the only worker writing to this plan. Which day is the newest is asked
    here, once no other write of the plan can be on its way."""
    if await _verified_again_since(db, row):
        # This plan was found covered again after this check: the newer day is written, or is
        # owed and will be. Writing this one now could put the older day over it.
        logger.info("An older day a coverage was verified is left unwritten: the plan was verified again since",
                    extra={"check_id": str(check_id)})
        if row.write_tries > 1:
            # An earlier try of this older day was never answered: its request may have reached
            # the dental system all the same, after the newer day was written.
            await _newest_day_again(db, row, at, check_id)
        return _left()
    checked_at = row.checked_at or at
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    day = clinic_time.local_today(clinic.clinic_timezone, at=checked_at)
    await db.commit()  # no transaction waits on the dental system
    try:
        await system.mark_verified(row.coverage_ref, day)
    except RequestRefused as refused:
        # The system answered and said no: the plan was dropped or replaced since. Asking again
        # would get the same answer.
        logger.warning("The dental system refused the day a coverage was verified",
                       extra={"check_id": str(check_id), "error_type": type(refused).__name__})
        return _left()
    # Should a newer day have been written while this one was on its way (the plan's lock is held
    # on a connection that can be lost), this one landed last: the newer is sent once more.
    await _newest_day_again(db, row, at, check_id)
    return {"write_back": WRITTEN, "write_due_at": None, "written_at": at}


def _plan_lock(clinic: RegisteredClinics, coverage_ref: int) -> str:
    """The name one plan's writers share: the plan's id is the dental database's, and a DSO's
    clinics may keep their patients in one database (shared_database_of)."""
    shared = shared_database_of(clinic)
    database = f"dso-{shared}" if shared is not None else f"clinic-{clinic.id}"
    return f"eligibility-write:{database}:{coverage_ref}"


def _same_plan(row) -> list:
    """The other checks of the plan this check was about, in the same dental database: the
    clinic's own, and for a DSO whose clinics share one database, every clinic's."""
    dso_id = select(RegisteredClinics.dso_id).where(RegisteredClinics.id == row.clinic_id).scalar_subquery()
    shared = select(Dso.id).where(Dso.id == dso_id, Dso.shares_practice_database.is_(True)).scalar_subquery()
    return [or_(EligibilityCheck.clinic_id == row.clinic_id,
                EligibilityCheck.clinic_id.in_(select(RegisteredClinics.id).where(RegisteredClinics.dso_id == shared))),
            EligibilityCheck.coverage_ref == row.coverage_ref, EligibilityCheck.id != row.id]


async def _verified_again_since(db, row) -> bool:
    """Whether the same plan (coverage_ref, in the same dental database) has a later covered
    answer whose day is written or still owed. Then this check's day is the older one, and is
    not written."""
    if row.checked_at is None:
        return False
    return bool(await db.scalar(select(exists().where(
        *_same_plan(row), EligibilityCheck.write_back.in_((OWED, WRITTEN)),
        EligibilityCheck.checked_at > row.checked_at))))


async def _newest_day_again(db, row, at: datetime, check_id: UUID) -> None:
    """This older day may have reached the dental system after a newer day of the same plan was
    written. The newest written day is owed once more, so it is the one that stands there: the
    same date sent again changes nothing where it already stood. Saved with this check's own
    outcome (the caller commits)."""
    if row.checked_at is None:
        return
    newest = await db.scalar(select(EligibilityCheck.id)
                             .where(*_same_plan(row), EligibilityCheck.write_back == WRITTEN,
                                    EligibilityCheck.checked_at > row.checked_at)
                             .order_by(EligibilityCheck.checked_at.desc()).limit(1))
    if newest is None:
        return
    await db.execute(update(EligibilityCheck)
                     .where(EligibilityCheck.id == newest, EligibilityCheck.write_back == WRITTEN)
                     .values(write_back=OWED, write_due_at=at, write_tries=0)
                     .execution_options(synchronize_session=False))
    logger.info("A newer day a coverage was verified is written again: an older day may have arrived after it",
                extra={"check_id": str(check_id), "newer_check_id": str(newest)})


def _again(tries: int, at: datetime) -> dict:
    """After a try that failed: owed again later, or left unwritten once every retry is used."""
    if tries > len(RETRY_AFTER):
        return _left()
    return {"write_back": OWED, "write_due_at": at + RETRY_AFTER[tries - 1]}


def _left() -> dict:
    return {"write_back": NOT_WRITTEN, "write_due_at": None}


def _now() -> datetime:
    return datetime.now(timezone.utc)
