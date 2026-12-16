"""A booking or a change FumiSync sends to a dental system that writes it later: Dentrix, Eaglesoft
and Dentrix Enterprise (owner, 2026-12-16).

NexHealth accepts what FumiSync sends at once, and the program on the clinic's server writes it into
the dental system on its next cycle, while the server is on. So the sync log shows Pending until
NexHealth says how it went, by webhook (installed_webhooks):

- written (appointment_insertion.complete; for a change, appointment_updated showing what we sent):
  Synced.
- not written (.failed or .incomplete): NexHealth never tries again by itself. The sweep looks at
  the booking first (resend_due): if the dental system has it after all (its foreign_id is set), it
  is Synced. If not, the booking is cancelled in NexHealth before it is sent again, so a later
  re-run by NexHealth's support cannot put the patient in twice, and it is sent once more
  (RESENDS), through the journal (external_operations) as the clinic line's bookings are: if
  its answer is lost, nothing more is sent until the dental system is read for it. A change is
  sent again as it was.
- timed out (.timed_out): the visit's time came before the clinic's server wrote it. Not sent
  again, as NexHealth takes no booking that has started.

Not written in the end: the sync log says Failed and why, and the clinic's team gets a bell notice
(booking_not_written) to book it in the dental system by hand if the visit is still on. Nothing is
cancelled in the CRM (my default, 2026-12-16): that would tell the patient the visit is off.

What became of a write is NexHealth's word alone (owner, 2026-12-16: "let NexHealth give us the
feedback, then act on it"): nothing reads the system to look for it. The one read made is before a
write is sent again, as NexHealth's docs ask: the booking may be in the dental system after all.

NexHealth's word can come before FumiSync has saved the write it is about: the clinic's server
wrote it in the moment between NexHealth taking it and FumiSync noting it Pending, or while the
sweep was sending it again (review, 2026-12-16). Such a word is kept (PracticeWriteAnswer, an hour:
KEEP), and the write takes it once saved, in the order the words came. A booking takes every word
kept for its id (the id is new: each is about it); a change, those that came since it was sent.

NexHealth's words carry no id of the write they answer, only the appointment's, and when it
happened (event_time). So a word dated before the write was sent is about an earlier write of the
same appointment, come late, and one dated no later than the newest the write already took is that
same word sent again (NexHealth sends a word again when it was not answered 2xx): neither settles
the write (review, 2026-12-16: a late confirmation of an older change, or a repeated failure,
settled the newer one). A change is written only once the appointment shows what it sent.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import delete, select

from app.domain.appointment_status import BROKEN, SCHEDULED
from app.domain.errors import NotFound, RequestRefused, UnexpectedAnswer
from app.domain.ids import exact_id
from app.domain.operations import ReconciliationRequired
from app.infrastructure.clinic_lock import ClinicBusyError, clinic_sync_lock
from app.infrastructure.database import reload_expired
from app.integrations.practice.nexhealth.client import utc_text
from app.integrations.practice.registry import practice_system_for, practice_system_name
from app.models.entities import (Appointments, AppointmentSyncLog, PracticeWrite, PracticeWriteAnswer, RegisteredClinics,
                                 SyncFailureSource, SyncStatus, UserNotification)
from app.services import sync_alerts
from app.security.encryption import hash_lookup
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from app.services.booking_rules import DATETIME_FORMAT
from app.services.clinic_time import format_local, zone
from app.services.external_operations import ExternalOperations
from app.services.practice_sending import CANNOT_ASK

logger = logging.getLogger(__name__)

CREATE, CHANGE = "create", "change"
PENDING, RESEND, WRITTEN, FAILED = "pending", "resend", "written", "failed"
OPEN = (PENDING, RESEND)
RESENDS = 1                          # a booking the system did not write is sent again once
SAME_MOMENT = timedelta(seconds=60)
BELL = "booking_not_written"         # the clinic team's bell notice (UserNotification.kind)
KEEP = timedelta(hours=1)            # a word that came before its write was saved is kept this long
CLOCKS = timedelta(seconds=30)       # how far NexHealth's clock and ours may differ
KEPT = "kept"
ANSWER_KEYS = ("start_time", "end_time", "operatory_id", "cancelled")  # all a word is read by (_shows)

# Why it was not written, in the clinic's words (system: the dental system, e.g. "Dentrix").
TIMED_OUT = "timed_out"
NOT_TAKEN = "not_taken"
GONE = "gone"
SWITCHED_OFF = "switched_off"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def writes_later(practice) -> bool:
    """Whether the clinic's dental system writes what it accepts later (NexHealthPractice)."""
    return bool(getattr(practice, "writes_later", False))


def _moment(value) -> datetime | None:
    """NexHealth's "2026-12-18T15:00:00.000Z", or FumiSync's own "2026-12-18T15:00:00+0000"."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":
        text = f"{text[:-2]}:{text[-2:]}"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _utc(moment)


# ------------------------------------------------------------------ sent

async def expect(db, clinic: RegisteredClinics, sync_log: AppointmentSyncLog | None, *, action: str,
                 apt_num: int | None, chair: int | None, start: datetime | None, end: datetime | None,
                 status: str, sent_from: datetime, logs: AppointmentSyncLogService) -> PracticeWrite | None:
    """The clinic line booked (action "created") or changed ("updated") an appointment in a system
    that writes it later: it waits for the system's word, and its sync log reads Pending. start
    and end are on the clinic's wall clock. sent_from: when the clinic line began sending it, so
    a change takes the words kept since then (_take_kept)."""
    if action not in ("created", "updated") or apt_num is None or start is None or end is None:
        return None
    tz = zone(clinic.clinic_timezone)
    starts = _utc(start.replace(tzinfo=tz) if start.tzinfo is None else start)
    ends = _utc(end.replace(tzinfo=tz) if end.tzinfo is None else end)
    kind = CREATE if action == "created" else CHANGE
    now = _now()
    # A newer write of the same appointment: what the system says of an older one still waiting
    # no longer says how the appointment stands, so the older one is settled by this one.
    for older in (await db.scalars(select(PracticeWrite).where(
            PracticeWrite.clinic_id == clinic.id, PracticeWrite.apt_num == apt_num,
            PracticeWrite.state.in_(OPEN)))).all():
        older.state, older.answer, older.settled_at = WRITTEN, "replaced by a newer change", now
        if older.sync_log_id is not None and (older.sync_log_id != (sync_log.id if sync_log else None)):
            older_log = await db.get(AppointmentSyncLog, older.sync_log_id)
            if older_log is not None and older_log.write_state == PENDING:
                older_log.write_state = None
    appointment_id = await db.scalar(select(Appointments.id).where(
        Appointments.clinic_id == clinic.id, Appointments.AptNum == apt_num).limit(1))
    write = PracticeWrite(
        id=uuid4(), clinic_id=clinic.id, sync_log_id=sync_log.id if sync_log is not None else None,
        appointment_id=appointment_id, kind=kind, apt_num=int(apt_num),
        sent={"start": utc_text(starts), "end": utc_text(ends), "chair": chair,
              "cancelled": kind == CHANGE and status == BROKEN},
        starts_at=starts, sent_at=_utc(sent_from), state=PENDING, resends=0)
    db.add(write)
    system = practice_system_name(clinic)
    if sync_log is not None:
        await logs.mark_write_pending(sync_log, reason=_pending_reason(system, kind))
    else:
        await db.commit()
    await _take_kept(db, clinic, write, since=None if kind == CREATE else sent_from)
    return write


def _pending_reason(system: str, kind: str, *, again: bool = False) -> str:
    what = "booking" if kind == CREATE else "change"
    if again:
        return (f"{system} did not write this {what} the first time, so it was sent again. Waiting for the clinic's "
                f"server to write it into {system}.")
    return f"Sent to {system}. Waiting for the clinic's server to write it into {system}."


# ------------------------------------------------------------------ what the system says

async def _open_write(db, clinic_id: UUID, apt_num: int, kind: str) -> PracticeWrite | None:
    """The write waiting for the system's word, as saved now and held until the next commit: two
    words about it (or a word and the sweep) never settle it each from what it read before the
    other wrote."""
    return await db.scalar(select(PracticeWrite).where(
        PracticeWrite.clinic_id == clinic_id, PracticeWrite.apt_num == apt_num, PracticeWrite.kind == kind,
        PracticeWrite.state.in_(OPEN)).order_by(PracticeWrite.sent_at.desc()).limit(1)
        .with_for_update().execution_options(populate_existing=True))


async def booking_answered(db, clinic: RegisteredClinics, *, result: str, row: dict,
                           at: datetime | None = None) -> str:
    """appointment_insertion.<result> for a booking FumiSync sent, which happened at `at` (NexHealth's
    event_time). What became of it, for the log."""
    apt_num = exact_id(row.get("id"))
    if apt_num is None:
        return "ignored"
    write = await _open_write(db, clinic.id, apt_num, CREATE)
    if write is None:
        if result == "complete":
            # Written after all, once we had given up on it (NexHealth's support may run a failed
            # write again): it stands, so the log does too.
            late = await db.scalar(select(PracticeWrite).where(
                PracticeWrite.clinic_id == clinic.id, PracticeWrite.apt_num == apt_num, PracticeWrite.kind == CREATE,
                PracticeWrite.state == FAILED).order_by(PracticeWrite.sent_at.desc()).limit(1))
            if late is not None:
                await _written(db, clinic, late, answer="appointment_insertion.complete", late=True)
                return "written"
        # Before FumiSync saved the booking: kept for it.
        return await _keep(db, clinic, apt_num, CREATE, result, row, at)
    return await _settle(db, clinic, write, result=result, row=row, at=at)


async def change_answered(db, clinic: RegisteredClinics, *, result: str | None, row: dict,
                          at: datetime | None = None) -> str:
    """appointment_updated: a change FumiSync sent was written (no result, and the appointment
    shows what was sent), or not (.failed, .timed_out, .incomplete). An appointment_updated that
    does not show what was sent is a change made at the front desk: ours still waits."""
    apt_num = exact_id(row.get("id"))
    if apt_num is None:
        return "ignored"
    write = await _open_write(db, clinic.id, apt_num, CHANGE)
    if write is None or (write.state == RESEND and result != "timed_out"):
        # No change waits: FumiSync's is not saved yet, or none was sent. One to be sent again:
        # the word may be on it being sent right now. Kept, for the change that takes it.
        if write is None and result is None and not await _ours(db, clinic, apt_num):
            await db.commit()
            return "unknown"  # an appointment FumiSync never booked: nothing of ours to answer
        return await _keep(db, clinic, apt_num, CHANGE, result, row, at)
    return await _settle(db, clinic, write, result=result, row=row, at=at)


async def _settle(db, clinic: RegisteredClinics, write: PracticeWrite, *, result: str | None, row: dict,
                  at: datetime | None) -> str:
    """The system's word on a write that waits for it, which happened at `at`."""
    if not _about(write, at):
        await db.commit()
        return "earlier"  # an earlier write's word come late, or this one's again
    event = "appointment_insertion" if write.kind == CREATE else "appointment_updated"
    if result in (None, "complete"):
        # A booking's .complete: written. A change is confirmed by a plain appointment_updated,
        # written once the appointment shows what it sent: one that does not is a change made at
        # the front desk, and ours still waits.
        if write.kind == CREATE or (write.state == PENDING and _shows(write, row)):
            _took(write, at)
            await _written(db, clinic, write, answer=f"{event}.{result}" if result else event)
            return "written"
        await db.commit()
        return "waiting"
    _took(write, at)
    if result == "timed_out":
        await _not_written(db, clinic, write, why=TIMED_OUT, answer=f"{event}.timed_out")
        return "not_written"
    return await _to_resend(db, write, answer=f"{event}.{result}")


def _about(write: PracticeWrite, at: datetime | None) -> bool:
    """Whether a word that happened at `at` can be about the write as last sent: not dated before it
    was sent (beyond the clocks' difference), nor at or before the newest word it took. Not dated:
    taken as it comes."""
    if at is None:
        return True
    if at < _utc(write.sent_at) - CLOCKS:
        return False
    return write.answered_at is None or at > _utc(write.answered_at)


def _took(write: PracticeWrite, at: datetime | None) -> None:
    if at is not None:
        write.answered_at = at


async def _ours(db, clinic: RegisteredClinics, apt_num: int) -> bool:
    return await db.scalar(select(Appointments.id).where(
        Appointments.clinic_id == clinic.id, Appointments.AptNum == apt_num).limit(1)) is not None


# ------------------------------------------------------------------ a word before its write

async def _keep(db, clinic: RegisteredClinics, apt_num: int, kind: str, result: str | None, row: dict,
                at: datetime | None) -> str:
    """A word no write waits for yet: kept for the one that takes it (_take_kept). Only what it is
    read by is kept, no patient details."""
    answer_id = uuid4()
    db.add(PracticeWriteAnswer(id=answer_id, clinic_id=clinic.id, apt_num=apt_num, kind=kind, result=result,
                               shown={key: row.get(key) for key in ANSWER_KEYS}, received_at=_now(),
                               happened_at=at))
    await db.commit()
    # Its write saved (or sent again) meanwhile, after it looked for what was kept: taken here.
    write = await _open_write(db, clinic.id, apt_num, kind)
    if write is not None and (kind == CREATE or write.state == PENDING):
        return await _apply_kept(db, clinic, write, PracticeWriteAnswer.id == answer_id) or KEPT
    await db.commit()
    return KEPT


async def _take_kept(db, clinic: RegisteredClinics, write: PracticeWrite, *, since: datetime | None) -> None:
    """A write just saved, or sent again, takes the words kept for it: a booking all those for its
    id (since None: the id is new, so each is about it); a change, those that came since it was
    sent (the appointment's earlier ones are about other changes)."""
    which = [PracticeWriteAnswer.clinic_id == clinic.id, PracticeWriteAnswer.apt_num == write.apt_num,
             PracticeWriteAnswer.kind == write.kind, PracticeWriteAnswer.received_at >= _now() - KEEP]
    if since is not None:
        which.append(PracticeWriteAnswer.received_at >= since)
    await _apply_kept(db, clinic, write, *which)


async def _apply_kept(db, clinic: RegisteredClinics, write: PracticeWrite, *which) -> str | None:
    """The kept words chosen (which), taken out (each by one taker only) and settled on the write in
    the order they came, until it no longer waits. What the last one made of it."""
    taken = (await db.execute(delete(PracticeWriteAnswer).where(*which).returning(
        PracticeWriteAnswer.result, PracticeWriteAnswer.shown, PracticeWriteAnswer.received_at,
        PracticeWriteAnswer.happened_at).execution_options(synchronize_session=False))).all()
    outcome = None
    for result, row, _, at in sorted(taken, key=lambda answer: _utc(answer.received_at)):
        write = await db.scalar(select(PracticeWrite).where(PracticeWrite.id == write.id).with_for_update()
                                .execution_options(populate_existing=True))
        if write is None or write.state not in OPEN:
            break
        outcome = await _settle(db, clinic, write, result=result, row=row, at=_utc(at) if at else None)
    await db.commit()
    return outcome


def _shows(write: PracticeWrite, row: dict) -> bool:
    """Whether the appointment as the system has it is what the change sent: cancelled, or at the
    start, end and chair sent (review, 2026-12-16: the start alone took a wrong chair or length
    as written)."""
    cancelled = bool(write.sent.get("cancelled"))
    if bool(row.get("cancelled")) != cancelled:
        return False
    if cancelled:
        return True
    for sent_key, row_key in (("start", "start_time"), ("end", "end_time")):
        sent, there = _moment(write.sent.get(sent_key)), _moment(row.get(row_key))
        if sent is None or there is None or abs(sent - there) > SAME_MOMENT:
            return False
    chair = exact_id(write.sent.get("chair"))
    return chair is None or exact_id(row.get("operatory_id")) == chair


async def _to_resend(db, write: PracticeWrite, *, answer: str) -> str:
    """Not written: the sweep sends it again, under the clinic's lock (resend_due)."""
    if write.state == PENDING:
        write.state, write.answer = RESEND, answer
    await db.commit()
    return "resend"


async def _written(db, clinic: RegisteredClinics, write: PracticeWrite, *, answer: str, late: bool = False) -> None:
    write.state, write.answer, write.settled_at = WRITTEN, answer, _now()
    system = practice_system_name(clinic)
    what = "booking" if write.kind == CREATE else "change"
    log = await db.get(AppointmentSyncLog, write.sync_log_id) if write.sync_log_id is not None else None
    logs = AppointmentSyncLogService(db)
    if log is None:
        await db.commit()
        return
    if late:
        # Failed before: it is a success after all, counted again.
        log.sync_status, log.failure_source = SyncStatus.PROCESSED, SyncFailureSource.NONE
        log.counts_toward_usage = log.is_billable = True
    await logs.mark_written(log, reason=f"Written into {system} by the clinic's server"
                                        + (" after all, once it had been reported as not written" if late else "")
                                        + f": the {what} is in {system}.")


async def _not_written(db, clinic: RegisteredClinics, write: PracticeWrite, *, why: str, answer: str | None) -> None:
    """In the end not written: the log says Failed and why; the clinic's team gets a bell notice."""
    write.state, write.answer, write.settled_at = FAILED, answer or write.answer, _now()
    system = practice_system_name(clinic)
    when = format_local(write.starts_at, clinic.clinic_timezone)
    reason = _failure_words(system, write.kind, why)
    log = await db.get(AppointmentSyncLog, write.sync_log_id) if write.sync_log_id is not None else None
    what = "A booking" if write.kind == CREATE else "A change to the appointment"
    words = f"{what} on {when} did not reach {system}. {reason} The sync log shows which patient."
    for user in await sync_alerts.clinic_team(db, clinic):
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=BELL, clinic_id=clinic.id, message=words))
    if log is not None:
        await AppointmentSyncLogService(db).mark_not_written(log, reason=reason)
    else:
        await db.commit()
    logger.warning("A write the dental system accepted was not written into it",
                   extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "kind": write.kind, "why": why})


def _failure_words(system: str, kind: str, why: str) -> str:
    what = "booking" if kind == CREATE else "change"
    by_hand = (f"If the visit is still on, book it in {system} by hand." if kind == CREATE
               else f"Make the change in {system} by hand if it still applies.")
    if why == TIMED_OUT:
        return (f"The clinic's server did not write this {what} into {system} before the visit's time: the server "
                f"was off or not syncing. {by_hand}")
    if why == NOT_TAKEN:
        return (f"{system} would not take this {what}, even when it was sent again. The usual causes: the time was "
                f"already taken in {system}, or it refused the patient's details. {by_hand}")
    if why == GONE:
        return f"{system} no longer has this {what}, so it could not be sent again. {by_hand}"
    return f"The clinic was switched off before {system} wrote this {what}, so it was not sent again. {by_hand}"


# ------------------------------------------------------------------ sent again (the sweep)

async def resend_due(db) -> dict:
    """Every clinic with a write the system said it did not write: sent again, each clinic under
    its lock, so its line is not booking the same appointment meanwhile. A busy clinic waits for
    the next sweep. Words kept longer than KEEP are let go: no write came to take them."""
    await db.execute(delete(PracticeWriteAnswer).where(PracticeWriteAnswer.received_at < _now() - KEEP)
                     .execution_options(synchronize_session=False))
    clinic_ids = list(await db.scalars(select(PracticeWrite.clinic_id).where(PracticeWrite.state == RESEND)
                                       .distinct().limit(40)))
    await db.commit()
    done = busy = 0
    for clinic_id in clinic_ids:
        try:
            async with clinic_sync_lock(db, clinic_id):
                done += await resend_for_clinic(db, clinic_id)
        except ClinicBusyError:
            busy += 1
        except Exception:  # one clinic's trouble never holds up the others
            await db.rollback()
            logger.exception("A clinic's unwritten writes could not be looked after",
                             extra={"clinic_id": str(clinic_id)})
    return {"clinics": len(clinic_ids), "settled": done, "busy": busy}


async def resend_for_clinic(db, clinic_id: UUID) -> int:
    """The caller holds the clinic's lock. How many writes it settled or sent again.

    Each write is read again by its id before it is looked after: one write's trouble rolls the
    session back, which expires every row it had loaded, and reading an expired row in an async
    session raises (review, 2026-12-16: the next write, and the clinics after it, were never
    reached)."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    write_ids = list(await db.scalars(select(PracticeWrite.id).where(
        PracticeWrite.clinic_id == clinic_id, PracticeWrite.state == RESEND).order_by(PracticeWrite.sent_at)))
    await db.commit()
    if clinic is None or not write_ids:
        return 0
    system = None
    if not clinic.is_disabled:
        try:
            system = practice_system_for(clinic)
        except Exception:
            logger.exception("A clinic's dental system could not be reached to send a write again",
                             extra={"clinic_id": str(clinic_id)})
            return 0
    settled = 0
    for write_id in write_ids:
        try:
            await reload_expired(db, clinic)
            write = await db.get(PracticeWrite, write_id, populate_existing=True)
            if write is None or write.state != RESEND:
                await db.commit()  # settled meanwhile, by a word from the system
                continue
            if system is None:  # switched off: nothing is sent again
                await _not_written(db, clinic, write, why=SWITCHED_OFF, answer=None)
                settled += 1
            elif await _send_again(db, clinic, system, write):
                settled += 1
        except Exception:  # one write's trouble never holds up the clinic's others
            await db.rollback()
            logger.exception("A write the dental system did not write could not be looked after",
                             extra={"clinic_id": str(clinic_id), "write_id": str(write_id)})
    return settled


async def _send_again(db, clinic: RegisteredClinics, system, write: PracticeWrite) -> bool:
    """One write the system did not write. False: it could not be asked, or a booking sent again
    is not known to have reached the system yet; the next sweep tries."""
    started = _now()  # the system's word on what is sent below comes after this
    if _utc(write.starts_at) <= started:
        await _not_written(db, clinic, write, why=TIMED_OUT, answer=None)
        return True
    try:
        row = await system.client.appointment(write.apt_num)
    except NotFound:
        row = None
    except CANNOT_ASK:
        return False
    if write.kind == CREATE and row is not None and row.get("foreign_id"):
        await _written(db, clinic, write, answer=write.answer or "foreign_id")  # in the dental system after all
        return True
    if row is None:
        await _not_written(db, clinic, write, why=GONE, answer=None)
        return True
    if write.resends >= RESENDS:
        await _not_written(db, clinic, write, why=NOT_TAKEN, answer=None)
        return True
    key = None
    try:
        if write.kind == CREATE:
            new_id, key = await _book_again(db, clinic, system, write, row)
        else:
            # A change sets fixed values: sent twice, it does no harm.
            await system.client.update_appointment(write.apt_num, _change_body(write))
            new_id = None
    except ReconciliationRequired:
        # A booking sent again earlier whose answer was lost: nothing is sent until the
        # stuck-operations check reads the dental system (reconciliation_checks). Found there,
        # the next sweep takes its id from the journal; not there, it is sent again.
        await reload_expired(db, clinic, write)
        await db.commit()
        return False
    except RequestRefused as exc:  # before CANNOT_ASK, which a refusal is one of too
        await reload_expired(db, clinic, write)
        logger.warning("A write the dental system did not write could not be sent again",
                       extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "error": type(exc).__name__})
        await _not_written(db, clinic, write, why=NOT_TAKEN, answer=None)
        return True
    except CANNOT_ASK:
        # Not sent, or not known to be: a booking's journal holds it as unknown (above).
        await reload_expired(db, clinic, write)
        await db.commit()
        return False
    write.resends += 1
    if new_id is not None:
        await _moved_to(db, clinic, write, new_id)
    if key is not None:
        await ExternalOperations(db).mark_applied(key)  # with the records that follow the new booking
    write.state, write.sent_at = PENDING, started
    log = await db.get(AppointmentSyncLog, write.sync_log_id) if write.sync_log_id is not None else None
    if log is not None:
        await AppointmentSyncLogService(db).mark_write_pending(
            log, reason=_pending_reason(practice_system_name(clinic), write.kind, again=True))
    else:
        await db.commit()
    await _take_kept(db, clinic, write, since=started)  # its word may have come while it was being sent
    return True


def _resend_key(clinic: RegisteredClinics, write: PracticeWrite) -> str:
    """The journal's key for the booking sent again: as the clinic line's own bookings
    (appointment_create:<clinic>:<hash>), so the stuck-operations check settles it the same way."""
    return f"appointment_create:{clinic.id}:{hash_lookup(f'practice_write:{write.id}:resend:{write.resends + 1}')}"


async def _book_again(db, clinic: RegisteredClinics, system, write: PracticeWrite, row: dict) -> tuple[int, str]:
    """Cancel the booking the system did not write, then book it again as it was: (its new id,
    the journal's key). Cancelled first (the one change NexHealth takes before a booking is
    written): NexHealth's support may run a failed write again later, and both would then be in
    the dental system. The booking goes through the journal (external_operations), like the
    clinic line's own: an answer lost on the way back never books the patient twice (review,
    2026-12-16)."""
    if not row.get("cancelled"):
        await system.client.update_appointment(write.apt_num, {"cancelled": True})
    appt = {key: row.get(key) for key in ("patient_id", "provider_id", "operatory_id", "start_time", "end_time")}
    if any(value in (None, "") for value in appt.values()):
        raise RequestRefused("The booking to send again is missing its patient, dentist, chair or time")
    if row.get("note"):
        appt["note"] = row["note"]
    tz = zone(clinic.clinic_timezone)
    start, end = _moment(appt["start_time"]), _moment(appt["end_time"])
    if start is None or end is None:
        raise RequestRefused("The booking to send again has a time FumiSync cannot read")
    # In the core's words, as the clinic line keeps its bookings: what the check looks for.
    request = {"patient_id": appt["patient_id"], "chair": appt["operatory_id"],
               "start": start.astimezone(tz).strftime(DATETIME_FORMAT), "end": end.astimezone(tz).strftime(DATETIME_FORMAT),
               "status": SCHEDULED, "note": appt.get("note"), "replaces": write.apt_num}

    async def create():
        created = await system.client.create_appointment(appt)
        new_id = exact_id(created.get("id") if isinstance(created, dict) else None)
        if new_id is None:  # it may have booked: unknown, not refused
            raise UnexpectedAnswer("The system answered the booking sent again without its id")
        return {"AptNum": new_id}

    key = _resend_key(clinic, write)
    await db.commit()  # the journal commits: nothing else may be waiting in the session
    result = await ExternalOperations(db).execute(key=key, resource_id=write.id, action="appointment_create",
                                                  request=request, call=create)
    return int(result["AptNum"]), key


def _change_body(write: PracticeWrite) -> dict:
    sent = write.sent
    if sent.get("cancelled"):
        return {"cancelled": True}
    body = {"start_time": sent["start"], "end_time": sent["end"]}
    if sent.get("chair") is not None:
        body["operatory_id"] = sent["chair"]
    return body


async def _moved_to(db, clinic: RegisteredClinics, write: PracticeWrite, new_id: int) -> None:
    """The booking sent again is the appointment now: our records follow it."""
    old = write.apt_num
    for row in (await db.scalars(select(Appointments).where(
            Appointments.clinic_id == clinic.id, Appointments.AptNum == old))).all():
        row.AptNum = new_id
    if write.sync_log_id is not None:
        log = await db.get(AppointmentSyncLog, write.sync_log_id)
        if log is not None:
            log.apt_num = new_id
    write.replaced, write.apt_num = old, new_id
