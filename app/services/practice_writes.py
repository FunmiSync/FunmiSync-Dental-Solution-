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
  (RESENDS). A change is sent again as it was.
- timed out (.timed_out): the visit's time came before the clinic's server wrote it. Not sent
  again, as NexHealth takes no booking that has started.

Not written in the end: the sync log says Failed and why, and the clinic's team gets a bell notice
(booking_not_written) to book it in the dental system by hand if the visit is still on. Nothing is
cancelled in the CRM (my default, 2026-12-16): that would tell the patient the visit is off.

What became of a write is NexHealth's word alone (owner, 2026-12-16: "let NexHealth give us the
feedback, then act on it"): nothing reads the system to look for it. The one read made is before a
write is sent again, as NexHealth's docs ask: the booking may be in the dental system after all.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import select

from app.domain.appointment_status import BROKEN
from app.domain.errors import NotFound, RequestRefused
from app.domain.ids import exact_id
from app.infrastructure.clinic_lock import ClinicBusyError, clinic_sync_lock
from app.integrations.practice.nexhealth.client import utc_text
from app.integrations.practice.registry import practice_system_for, practice_system_name
from app.models.entities import (Appointments, AppointmentSyncLog, PracticeWrite, RegisteredClinics, SyncFailureSource,
                                 SyncStatus, UserNotification)
from app.services import sync_alerts
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from app.services.clinic_time import format_local, zone
from app.services.practice_sending import CANNOT_ASK

logger = logging.getLogger(__name__)

CREATE, CHANGE = "create", "change"
PENDING, RESEND, WRITTEN, FAILED = "pending", "resend", "written", "failed"
OPEN = (PENDING, RESEND)
RESENDS = 1                          # a booking the system did not write is sent again once
SAME_MOMENT = timedelta(seconds=60)
BELL = "booking_not_written"         # the clinic team's bell notice (UserNotification.kind)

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
                 status: str, logs: AppointmentSyncLogService) -> PracticeWrite | None:
    """The clinic line booked (action "created") or changed ("updated") an appointment in a system
    that writes it later: it waits for the system's word, and its sync log reads Pending. start
    and end are on the clinic's wall clock."""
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
        starts_at=starts, sent_at=now, state=PENDING, resends=0)
    db.add(write)
    system = practice_system_name(clinic)
    if sync_log is not None:
        await logs.mark_write_pending(sync_log, reason=_pending_reason(system, kind))
    else:
        await db.commit()
    return write


def _pending_reason(system: str, kind: str, *, again: bool = False) -> str:
    what = "booking" if kind == CREATE else "change"
    if again:
        return (f"{system} did not write this {what} the first time, so it was sent again. Waiting for the clinic's "
                f"server to write it into {system}.")
    return f"Sent to {system}. Waiting for the clinic's server to write it into {system}."


# ------------------------------------------------------------------ what the system says

async def _open_write(db, clinic_id: UUID, apt_num: int, kind: str) -> PracticeWrite | None:
    return await db.scalar(select(PracticeWrite).where(
        PracticeWrite.clinic_id == clinic_id, PracticeWrite.apt_num == apt_num, PracticeWrite.kind == kind,
        PracticeWrite.state.in_(OPEN)).order_by(PracticeWrite.sent_at.desc()).limit(1))


async def booking_answered(db, clinic: RegisteredClinics, *, result: str, row: dict) -> str:
    """appointment_insertion.<result> for a booking FumiSync sent. What became of it, for the log."""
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
        await db.commit()
        return "unknown"
    if result == "complete":
        await _written(db, clinic, write, answer="appointment_insertion.complete")
        return "written"
    if result == "timed_out":
        await _not_written(db, clinic, write, why=TIMED_OUT, answer="appointment_insertion.timed_out")
        return "not_written"
    return await _to_resend(db, write, answer=f"appointment_insertion.{result}")


async def change_answered(db, clinic: RegisteredClinics, *, result: str | None, row: dict) -> str:
    """appointment_updated: a change FumiSync sent was written (no result, and the appointment
    shows what was sent), or not (.failed, .timed_out, .incomplete). An appointment_updated that
    does not show what was sent is a change made at the front desk: ours still waits."""
    apt_num = exact_id(row.get("id"))
    if apt_num is None:
        return "ignored"
    write = await _open_write(db, clinic.id, apt_num, CHANGE)
    if write is None:
        await db.commit()
        return "unknown"
    if result is None:
        if write.state == PENDING and _shows(write, row):
            await _written(db, clinic, write, answer="appointment_updated")
            return "written"
        await db.commit()
        return "waiting"
    if result == "timed_out":
        await _not_written(db, clinic, write, why=TIMED_OUT, answer="appointment_updated.timed_out")
        return "not_written"
    return await _to_resend(db, write, answer=f"appointment_updated.{result}")


def _shows(write: PracticeWrite, row: dict) -> bool:
    """Whether the appointment as the system has it is what the change sent."""
    cancelled = bool(write.sent.get("cancelled"))
    if bool(row.get("cancelled")) != cancelled:
        return False
    if cancelled:
        return True
    sent, there = _moment(write.sent.get("start")), _moment(row.get("start_time"))
    return sent is not None and there is not None and abs(sent - there) <= SAME_MOMENT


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
    the next sweep."""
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
    return {"clinics": len(clinic_ids), "settled": done, "busy": busy}


async def resend_for_clinic(db, clinic_id: UUID) -> int:
    """The caller holds the clinic's lock. How many writes it settled or sent again."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    writes = list(await db.scalars(select(PracticeWrite).where(
        PracticeWrite.clinic_id == clinic_id, PracticeWrite.state == RESEND).order_by(PracticeWrite.sent_at)))
    await db.commit()
    if clinic is None or not writes:
        return 0
    if clinic.is_disabled:
        for write in writes:
            await _not_written(db, clinic, write, why=SWITCHED_OFF, answer=None)
        return len(writes)
    try:
        system = practice_system_for(clinic)
    except Exception:
        logger.exception("A clinic's dental system could not be reached to send a write again",
                         extra={"clinic_id": str(clinic_id)})
        return 0
    settled = 0
    for write in writes:
        if await _send_again(db, clinic, system, write):
            settled += 1
    return settled


async def _send_again(db, clinic: RegisteredClinics, system, write: PracticeWrite) -> bool:
    """One write the system did not write. False: it could not be asked; the next sweep tries."""
    if _utc(write.starts_at) <= _now():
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
    # Counted before it is sent: should this process stop after sending, the next sweep does not
    # send it a third time.
    write.resends += 1
    await db.commit()
    try:
        if write.kind == CREATE:
            new_id = await _book_again(system, write, row)
        else:
            await system.client.update_appointment(write.apt_num, _change_body(write))
            new_id = None
    except RequestRefused as exc:  # before CANNOT_ASK, which a refusal is one of too
        logger.warning("A write the dental system did not write could not be sent again",
                       extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "error": type(exc).__name__})
        await _not_written(db, clinic, write, why=NOT_TAKEN, answer=None)
        return True
    except CANNOT_ASK:
        write.resends -= 1  # never reached the system
        await db.commit()
        return False
    if new_id is not None:
        await _moved_to(db, clinic, write, new_id)
    write.state, write.sent_at = PENDING, _now()
    log = await db.get(AppointmentSyncLog, write.sync_log_id) if write.sync_log_id is not None else None
    if log is not None:
        await AppointmentSyncLogService(db).mark_write_pending(
            log, reason=_pending_reason(practice_system_name(clinic), write.kind, again=True))
    else:
        await db.commit()
    return True


async def _book_again(system, write: PracticeWrite, row: dict) -> int:
    """Cancel the booking the system did not write, then book it again as it was. Cancelled first
    (the one change NexHealth takes before a booking is written): NexHealth's support may run a
    failed write again later, and both would then be in the dental system."""
    if not row.get("cancelled"):
        await system.client.update_appointment(write.apt_num, {"cancelled": True})
    appt = {key: row.get(key) for key in ("patient_id", "provider_id", "operatory_id", "start_time", "end_time")}
    if any(value in (None, "") for value in appt.values()):
        raise RequestRefused("The booking to send again is missing its patient, dentist, chair or time")
    if row.get("note"):
        appt["note"] = row["note"]
    created = await system.client.create_appointment(appt)
    new_id = exact_id(created.get("id"))
    if new_id is None:
        raise RequestRefused("The system answered the booking sent again without its id")
    return new_id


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
