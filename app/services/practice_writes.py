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
feedback, then act on it"): nothing reads the system to look for it. The reads made are before a
write is sent again, as NexHealth's docs ask (the booking may be in the dental system after all),
and for a booking whose word may have been missed: one sent again whose answer was lost, found
later by the stuck-operations check, and any booking or change whose word has not come VERIFY_AFTER
after it was sent (CHECK: read, less and less often, until it is known; _check_written). What a
read cannot tell is never taken for written nor for failed (review, 2026-12-16): read until a day
past the visit's time (UNSURE_FOR), it is then left to the clinic's team to check (REVIEW: the
sync log stays Pending, saying so, with a bell notice), and its word still settles it. A word
naming another patient than the write's settles nothing (_not_its_patient). Words kept before their write was saved are taken
as they would have been had they come then (_apply_kept), so the order they came in never changes
the outcome.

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

A newer change can replace an older one still waiting for its word, and that word can then come in
the moments around the newer one being sent: a failure dated after the newer one began could be
either's (review, 2026-12-16: an older change's timeout failed the newer one). So the newer one
counts the older words still to come (older_unanswered), and while any are, a failure is in doubt:
it never fails the write. The sweep sends the change again, as it was (a change sets fixed values:
sent twice, it does no harm), without counting it as its one more try, and the word that answers
it settles it. No word lowers the count, only that send clears it: a word carries no id, so one
sent twice cannot be told from two, and a count words lowered could be lowered twice by one
(review, 2026-12-16: an older failure sent twice cleared it, and the next older timeout failed
the newest change). The send does not end the doubt at once: an older word made just before it
may still be on its way, so a failure dated up to the clocks' difference after it (doubt_until) is
in doubt too, and sends it again, free, once more (review, 2026-12-16). The window is fixed at the
first such send, so its own words, later, end it.

Writes are sent again by their own job, rung by the sweep, fairly (reviews, 2026-12-16): the
clinics whose writes had their turn least recently first, those never first of all, then those
waiting longest; a write whose turn came a moment ago waits (TRY_EVERY); a busy clinic gives its
turn up; one whose dental system cannot be set up waits SETUP_WAIT; each clinic sends
WRITES_PER_TURN at most; and no write is started after RESEND_BUDGET.

Before a write is sent again (_send_again; reviews, 2026-12-16): what shows it was done already
comes first, the visit's time after it; the appointment read must be the one asked for (its id,
location and patient), or nothing is sent; no newer decision is overwritten (_newer_than): a change
FumiSync has taken from the dental system since stands, a booking cancelled there is never booked
again, and an appointment the system shows changed since, to something other than what it was
just before the change was sent (BEFORE), is for the clinic's team to check. A booking is sent
again only once it is known to be whole, and saved, before anything is cancelled; only once the
system confirms the cancel; and its new id is taken only from an answer about its own patient
(_book_again).

A booking's visit is when the system shows it now (review, 2026-12-17; _follows): moved there since
it was sent, the time it must be written by moved with it, so one moved earlier is never cancelled
and booked again once that time has come, and one moved later is not failed at its old time.

Only a cancel the system confirmed is FumiSync's own (review, 2026-12-17). One asked for whose
answer never came is nobody's: a cancel the system then shows goes to the CRM as any other
(cancelled_to_book_again), and one that never left FumiSync's server was never asked at all
(_CancelNotSent). And a confirmed one is FumiSync's only while the system shows the booking
cancelled: active again, someone made it so, and it is neither cancelled a second time nor booked
over (_active_again; found written, it is Synced). From then on a cancel of it is the clinic's, and
the clinic's line takes one as the system shows it when its turn comes, never on a message's word
(cancel_to_read_first): FumiSync's own cancel, its message come late, reads the same.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import DateTime, and_, delete, func, literal, or_, select, update

from app.domain.appointment_status import BROKEN, SCHEDULED
from app.domain.errors import NotFound, RequestRefused, UnexpectedAnswer
from app.domain.ids import exact_id
from app.domain.operations import ReconciliationRequired, RequestNotSent
from app.infrastructure.clinic_lock import ClinicBusyError, clinic_sync_lock
from app.infrastructure.database import reload_expired
from app.integrations.practice.nexhealth.client import utc_text
from app.integrations.practice.registry import (practice_events_for, practice_provider, practice_system_for,
                                                practice_system_name)
from app.models.entities import (Appointments, AppointmentSyncLog, InboundEvent, Patients, PracticeWrite,
                                 PracticeWriteAnswer, RegisteredClinics, SyncFailureSource, SyncStatus,
                                 UserNotification)
from app.services import sync_alerts
from app.services.clinic_connections import PRACTICE
from app.security.encryption import decode_json_secret, encrypt_json_secret, hash_lookup
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from app.services.booking_rules import DATETIME_FORMAT
from app.services.clinic_time import format_local, zone
from app.services.external_operations import ExternalOperations
from app.services.practice_sending import CANNOT_ASK

logger = logging.getLogger(__name__)

CREATE, CHANGE = "create", "change"
PENDING, RESEND, WRITTEN, FAILED = "pending", "resend", "written", "failed"
CHECK = "check"                      # sent, its word may have been missed: the job reads whether it was written
REVIEW = "review"                    # not known whether it was written, and no longer read: for the clinic's team
OPEN = (PENDING, RESEND, CHECK, REVIEW)
OWES_A_WORD = (PENDING, CHECK, REVIEW)
RESENDS = 1                          # a booking the system did not write is sent again once
SAME_MOMENT = timedelta(seconds=60)
BELL = "booking_not_written"         # the clinic team's bell notice (UserNotification.kind)
UNSURE_BELL = "booking_unconfirmed"  # and the one for a write left to the team to check (REVIEW)
KEEP = timedelta(hours=1)            # a word that came before its write was saved is kept this long
CLOCKS = timedelta(seconds=30)       # how far NexHealth's clock and ours may differ
KEPT = "kept"
REPLACED = "replaced by a newer change"
SUPERSEDED = "a newer change in the dental system stands"
CLINICS_PER_SWEEP = 40               # clinics the job sends writes again for, each run
WRITES_PER_TURN = 5                  # writes one clinic sends again in its turn; the rest wait for its next
RESEND_BUDGET = 120                  # seconds the job starts writes for; the rest are first next time
TRY_EVERY = timedelta(minutes=4)     # a write whose turn came less than this ago waits its next
SETUP_WAIT = timedelta(minutes=30)   # a clinic whose dental system cannot be set up waits this long
CHECK_EVERY = timedelta(minutes=30)  # a booking whose word may have been missed is read this often, at first
CHECK_AT_MOST = timedelta(hours=6)   # and at least this often, however long it has waited
VERIFY_AFTER = timedelta(hours=1)    # a booking still waiting for its word this long is read for it
GONE_AFTER = timedelta(minutes=30)   # an appointment the system says it has not, for this long, is gone
UNSURE_FOR = timedelta(hours=24)     # past its visit's time, a write not known either way is read this long
NEVER = datetime(1970, 1, 1, tzinfo=timezone.utc)
# All a word is read by (_shows, _not_its_patient): no patient details, only the system's number for them.
ANSWER_KEYS = ("start_time", "end_time", "operatory_id", "cancelled", "patient_id")
REBOOK = "rebook"                    # sent[REBOOK]: a booking to send again, saved before it is cancelled
BEFORE = "before"                    # sent[BEFORE]: the appointment as the system showed it just before a change
CANCEL = "cancel"                    # sent[CANCEL]: FumiSync's cancel before booking again: ASKED, then CONFIRMED
ASKED, CONFIRMED, REFUSED = "asked", "confirmed", "refused"
UNDONE = "undone"                    # confirmed, and the system then showed the booking active again
CANCELLING = (ASKED, CONFIRMED)      # FumiSync's cancel may have reached the system
MISSING = "missing"                  # sent[MISSING]: since when the system says it has no such appointment

# Why it was not written, in the clinic's words (system: the dental system, e.g. "Dentrix").
TIMED_OUT = "timed_out"
NOT_TAKEN = "not_taken"
GONE = "gone"
SWITCHED_OFF = "switched_off"
CHANGED_THERE = "changed_there"
CANCELLED_THERE = "cancelled_there"
WHOSE_CANCEL = "whose_cancel"
NOT_CANCELLED = "not_cancelled"
ACTIVE_AGAIN = "active_again"
INCOMPLETE = "incomplete"
DONE = ("succeeded", "applied")       # the journal's states for a call known to have happened
NOT_KNOWN = ("in_flight", "uncertain")  # and for one whose outcome is not known yet


class _Incomplete(Exception):
    """The booking to send again cannot be made whole from what the system shows: nothing is sent,
    nothing cancelled."""


class _NotTheOne(Exception):
    """The system answered a read of one appointment, or FumiSync's cancel of it, with another (its
    id, patient or location): nothing is sent on it."""


class _NotCancelled(Exception):
    """The system answered FumiSync's cancel, before booking again, without cancelling the booking:
    nothing is booked again, as both could then be written."""


class _SettledMeanwhile(Exception):
    """The system's word settled the write while it was being looked after: nothing more is done."""


class _TooLate(Exception):
    """The booking to send again has started, as the system has it now: nothing is cancelled,
    nothing booked."""


class _CancelNotSent(Exception):
    """FumiSync's cancel, before booking again, never left its server, or the system did nothing
    with it (RequestNotSent): the booking is as it was. before: what was noted of its cancel
    before this try (an earlier try's cancel may have been asked)."""

    def __init__(self, before: str | None):
        super().__init__("FumiSync's cancel was not sent")
        self.before = before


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
                 status: str, sent_from: datetime, logs: AppointmentSyncLogService,
                 before=None) -> PracticeWrite | None:
    """The clinic line booked (action "created") or changed ("updated") an appointment in a system
    that writes it later: it waits for the system's word, and its sync log reads Pending. start
    and end are on the clinic's wall clock. sent_from: when the clinic line began sending it, so
    a change takes the words kept since then (_take_kept). before: a change's appointment as the
    system showed it just before (PracticeAppointment), what the system shows again should it not
    write the change: anything else there later is someone's newer change (_newer_than)."""
    if action not in ("created", "updated") or apt_num is None or start is None or end is None:
        return None
    tz = zone(clinic.clinic_timezone)
    starts = _utc(start.replace(tzinfo=tz) if start.tzinfo is None else start)
    ends = _utc(end.replace(tzinfo=tz) if end.tzinfo is None else end)
    kind = CREATE if action == "created" else CHANGE
    now = _now()
    # A newer write of the same appointment: what the system says of an older one still waiting
    # no longer says how the appointment stands, so the older one is settled by this one. Its word
    # may still come, naming only the appointment: counted, so this one is never failed on it.
    unanswered = 0
    for older in (await db.scalars(select(PracticeWrite).where(
            PracticeWrite.clinic_id == clinic.id, PracticeWrite.apt_num == apt_num,
            PracticeWrite.state.in_(OPEN)))).all():
        if older.kind == kind:
            unanswered += (older.state in OWES_A_WORD) + (older.older_unanswered or 0)
        older.state, older.answer, older.settled_at = WRITTEN, REPLACED, now
        if older.sync_log_id is not None and (older.sync_log_id != (sync_log.id if sync_log else None)):
            older_log = await db.get(AppointmentSyncLog, older.sync_log_id)
            if older_log is not None and older_log.write_state == PENDING:
                older_log.write_state = None
    appointment_id = await db.scalar(select(Appointments.id).where(
        Appointments.clinic_id == clinic.id, Appointments.AptNum == apt_num).limit(1))
    sent = {"start": utc_text(starts), "end": utc_text(ends), "chair": chair,
            "cancelled": kind == CHANGE and status == BROKEN}
    if kind == CHANGE and before is not None:
        sent[BEFORE] = {"start": utc_text(_utc(before.start.replace(tzinfo=tz))),
                        "end": utc_text(_utc(before.end.replace(tzinfo=tz))), "chair": before.chair,
                        "cancelled": before.status == BROKEN}
    write = PracticeWrite(
        id=uuid4(), clinic_id=clinic.id, sync_log_id=sync_log.id if sync_log is not None else None,
        appointment_id=appointment_id, kind=kind, apt_num=int(apt_num), sent=sent,
        starts_at=starts, sent_at=_utc(sent_from), state=PENDING, resends=0, older_unanswered=unanswered)
    db.add(write)
    system = practice_system_name(clinic)
    if sync_log is not None:
        await logs.mark_write_pending(sync_log, reason=_pending_reason(system, kind))
    else:
        await db.commit()
    await _take_kept(db, clinic, write, since=None if kind == CREATE else sent_from)
    return write


def _pending_reason(system: str, kind: str, *, again: bool = False, doubt: bool = False) -> str:
    what = "booking" if kind == CREATE else "change"
    if doubt:
        return (f"{system} may not have written this {what}, so it was sent again to be sure. Waiting for the "
                f"clinic's server to write it into {system}.")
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
            written = await _written_late(db, clinic, apt_num, row)
            if written is not None:
                return written
        # Before FumiSync saved the booking: kept for it.
        return await _keep(db, clinic, apt_num, CREATE, result, row, at)
    if _cancelling(write):
        # About the booking FumiSync is cancelling to book again: kept, never settling it (review,
        # 2026-12-16: a confirmation that came while the sweep cancelled it was taken, and the sweep
        # then booked it again). Should the cancel be refused, the booking stands, and it is taken.
        return await _keep(db, clinic, apt_num, CREATE, result, row, at)
    return await _settle(db, clinic, write, result=result, row=row, at=at)


def _cancelling(write: PracticeWrite) -> bool:
    """A booking FumiSync asked the system to cancel, to book it again, and has not booked again:
    whether the system wrote it before the cancel reached it is no longer what says whether the
    patient is booked."""
    return write.kind == CREATE and write.state in OPEN and (write.sent or {}).get(CANCEL) in CANCELLING


async def _still(db, write: PracticeWrite, *states: str) -> bool:
    """The write read again under its lock (held to the next commit), the object in hand brought up
    to date: whether it is still in one of `states`. The system's word may have settled it while
    the system was being asked something (review, 2026-12-16: a booking confirmed while it was read
    was cancelled and booked again, and one confirmed while it was checked went back to CHECK)."""
    current = await db.scalar(select(PracticeWrite).where(PracticeWrite.id == write.id).with_for_update()
                              .execution_options(populate_existing=True))
    return current is not None and current.state in states


async def _written_late(db, clinic: RegisteredClinics, apt_num: int, row: dict) -> str | None:
    """A booking's .complete once FumiSync had given up on it (NexHealth's support may run a failed
    write again): it stands, so the log does too. None: no booking of FumiSync's failed with this id."""
    late = await db.scalar(select(PracticeWrite).where(
        PracticeWrite.clinic_id == clinic.id, PracticeWrite.apt_num == apt_num, PracticeWrite.kind == CREATE,
        PracticeWrite.state == FAILED).order_by(PracticeWrite.sent_at.desc()).limit(1))
    if late is None or (late.sent or {}).get(CANCEL) in CANCELLING:
        return None  # (one FumiSync asked the system to cancel: written or not, that cancel may stand)
    if await _not_its_patient(db, clinic, late, row):
        return "not_its_patient"
    await _written(db, clinic, late, answer="appointment_insertion.complete", late=True)
    return "written"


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
    if await _not_its_patient(db, clinic, write, row):
        return "not_its_patient"
    event = "appointment_insertion" if write.kind == CREATE else "appointment_updated"
    if result in (None, "complete"):
        # A booking's .complete: written. A change is confirmed by a plain appointment_updated,
        # written once the appointment shows what it sent: one that does not is a change made at
        # the front desk, and ours still waits.
        if write.kind == CREATE or (write.state in OWES_A_WORD and _shows(write, row)):
            _took(write, at)
            await _written(db, clinic, write, answer=f"{event}.{result}" if result else event)
            return "written"
        await db.commit()
        return "waiting"
    _took(write, at)
    if write.older_unanswered or _older_may_say(write, at):
        # In doubt: an older write it replaced may be what this word is about. Sent again, free,
        # and the word that answers that settles it; or found timed out, if its visit has started.
        write.older_unanswered = write.older_unanswered or 1  # this word may not be its own
        return await _to_resend(db, write, answer=f"{event}.{result}")
    if result == "timed_out":
        await _not_written(db, clinic, write, why=TIMED_OUT, answer=f"{event}.timed_out")
        return "not_written"
    return await _to_resend(db, write, answer=f"{event}.{result}")


async def _not_its_patient(db, clinic: RegisteredClinics, write: PracticeWrite, row: dict) -> bool:
    """Whether a word names another patient than the write's (review, 2026-12-16: a confirmation for
    the right appointment but another patient was taken). Such a word settles nothing; our team is
    told in the log, and the write is read for (VERIFY_AFTER) as one whose word never came. Either
    not known: it is not another."""
    given = row.get("patient_id") if isinstance(row, dict) else None
    patient = await _patient_of(db, write) if given is not None else None
    if patient is None or exact_id(given) == patient:
        return False
    logger.error("The dental system's word on an appointment named another patient; it settled nothing",
                 extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "kind": write.kind})
    await db.commit()
    return True


def _older_may_say(write: PracticeWrite, at: datetime | None) -> bool:
    """Whether a word may still be an older write's though the write was sent again to be sure:
    dated (or, undated, come) no later than doubt_until (review, 2026-12-16: an older timeout
    dated before the change was sent again, delayed on its way, failed it once the send had
    cleared the count)."""
    return write.doubt_until is not None and (at or _now()) <= _utc(write.doubt_until)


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
    read by is kept (ANSWER_KEYS), no patient details."""
    answer_id = uuid4()
    db.add(PracticeWriteAnswer(id=answer_id, clinic_id=clinic.id, apt_num=apt_num, kind=kind, result=result,
                               shown={key: row.get(key) for key in ANSWER_KEYS}, received_at=_now(),
                               happened_at=at))
    await db.commit()
    # Its write saved (or sent again) meanwhile, after it looked for what was kept: taken here.
    write = await _open_write(db, clinic.id, apt_num, kind)
    if write is not None and (kind == CREATE or write.state in OWES_A_WORD) and not _cancelling(write):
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
    """The kept words chosen (which), in the order they came, each taken as it would have been had
    it come now (review, 2026-12-16: a timeout and then a confirmation, both kept, failed a booking
    written; as they came, the confirmation would have set it right): settled on the write while it
    waits; a booking's confirmation once it was failed, written after all; a change's word while
    it waits to be sent again, left kept for that (_word_came). Each is taken out by one taker
    only. What the last one made of it."""
    chosen = (await db.execute(select(PracticeWriteAnswer.id, PracticeWriteAnswer.result).where(*which)
                               .order_by(PracticeWriteAnswer.received_at, PracticeWriteAnswer.id))).all()
    outcome = None
    for answer_id, result in chosen:
        write = await db.scalar(select(PracticeWrite).where(PracticeWrite.id == write.id).with_for_update()
                                .execution_options(populate_existing=True))
        if write is None:
            break
        if (write.kind == CHANGE and write.state == RESEND and result != "timed_out") or _cancelling(write):
            continue  # as change_answered and booking_answered keep it
        taken = (await db.execute(delete(PracticeWriteAnswer).where(PracticeWriteAnswer.id == answer_id).returning(
            PracticeWriteAnswer.shown, PracticeWriteAnswer.happened_at)
            .execution_options(synchronize_session=False))).first()
        if taken is None:
            continue  # another taker had it
        row, at = taken.shown or {}, _utc(taken.happened_at) if taken.happened_at else None
        if write.state in OPEN:
            outcome = await _settle(db, clinic, write, result=result, row=row, at=at)
        elif write.kind == CREATE and result == "complete" and write.state == FAILED:
            outcome = await _written_late(db, clinic, write.apt_num, row) or outcome
    await db.commit()
    return outcome


def _shows(write: PracticeWrite, row: dict) -> bool:
    """Whether the appointment as the system has it is what the change sent: cancelled, or at the
    start, end and chair sent (review, 2026-12-16: the start alone took a wrong chair or length
    as written)."""
    cancelled = bool(write.sent.get("cancelled"))
    if bool(row.get("cancelled")) != cancelled:
        return False
    return cancelled or _same_slot(write.sent, row)


def _as_before(write: PracticeWrite, row: dict) -> bool | None:
    """Whether the appointment as the system has it is as it was just before the change was sent:
    what the system shows when it set its record back. None: not known (a write saved before this
    was noted)."""
    before = (write.sent or {}).get(BEFORE)
    if not isinstance(before, dict):
        return None
    broken = row.get("cancelled") is True or row.get("patient_missed") is True
    if broken != bool(before.get("cancelled")):
        return False
    return broken or _same_slot(before, row)


def _same_slot(values: dict, row: dict) -> bool:
    for key, row_key in (("start", "start_time"), ("end", "end_time")):
        sent, there = _moment(values.get(key)), _moment(row.get(row_key))
        if sent is None or there is None or abs(sent - there) > SAME_MOMENT:
            return False
    chair = exact_id(values.get("chair"))
    return chair is None or exact_id(row.get("operatory_id")) == chair


async def _to_resend(db, write: PracticeWrite, *, answer: str) -> str:
    """Not written: the resend job sends it again, under the clinic's lock (resend_due), first in
    line."""
    if write.state in OWES_A_WORD:
        write.state, write.answer, write.turn_at = RESEND, answer, None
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
    if why == INCOMPLETE:
        return (f"{system} did not write this {what}, and its record of it is missing the patient, dentist, chair "
                f"or a time with a length, so FumiSync could not send it again. Nothing was cancelled. Check the "
                f"appointment in {system}. {by_hand}")
    if why == CANCELLED_THERE:
        return (f"{system} did not write this {what}, and its record of it was then cancelled, not by FumiSync. "
                f"FumiSync never books again what someone cancelled, so it was not sent again. {by_hand}")
    if why == WHOSE_CANCEL:
        return (f"{system} did not write this {what}. FumiSync asked {system} to cancel it before booking it again, "
                f"but its answer never came, and the {what} now shows cancelled. FumiSync cannot tell whether that "
                f"cancel was its own, so it did not book it again. Check the appointment in {system}. {by_hand}")
    if why == ACTIVE_AGAIN:
        return (f"{system} did not write this {what}, so FumiSync cancelled it there to send it again. Before it "
                f"was sent again, it was made active again in {system}. FumiSync did not cancel it a second time "
                f"or book over it. Check the appointment in {system}: if it is not there and the visit is still "
                f"on, book it by hand.")
    if why == NOT_CANCELLED:
        return (f"{system} did not write this {what}, and would not cancel it so that FumiSync could send it again. "
                f"Sent again while it stands, the patient could be booked twice, so it was not sent again. Check "
                f"the appointment in {system}. {by_hand}")
    if why == CHANGED_THERE:
        return (f"{system} did not write this {what}, and its record of the appointment changed after that, to "
                f"something else. FumiSync cannot tell whether someone changed it there, so it did not send its "
                f"{what} again over it. Check the appointment in {system}. {by_hand}")
    return f"The clinic was switched off before {system} wrote this {what}, so it was not sent again. {by_hand}"


async def _unsure(db, clinic: RegisteredClinics, write: PracticeWrite) -> None:
    """Not known whether it was written, a day after its visit's time (UNSURE_FOR): the system
    never said, and reading it could not tell (review, 2026-12-16: NexHealth out of reach at the
    visit's time failed a booking that may have been written). Neither Synced nor Failed: the sync
    log stays Pending, saying so, and the clinic's team is asked to check. Nothing more is read or
    sent; the system's word, should it come, still settles it."""
    write.state = REVIEW
    system = practice_system_name(clinic)
    when = format_local(write.starts_at, clinic.clinic_timezone)
    if write.kind == CREATE:
        what, reason = "A booking", (
            f"{system} never said whether the clinic's server wrote this booking, and FumiSync could not confirm it "
            f"either way. Check {system}: if the booking is not there and the visit is still on, book it by hand.")
    else:
        what, reason = "A change to the appointment", (
            f"{system} never said whether the clinic's server wrote this change, and FumiSync could not confirm it "
            f"either way. Check the appointment in {system}, and make the change by hand if it is not there and "
            f"still applies.")
    for user in await sync_alerts.clinic_team(db, clinic):
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=UNSURE_BELL, clinic_id=clinic.id,
                                message=f"{what} on {when} may not have reached {system}. {reason} The sync log "
                                        f"shows which patient."))
    log = await db.get(AppointmentSyncLog, write.sync_log_id) if write.sync_log_id is not None else None
    if log is not None:
        await AppointmentSyncLogService(db).mark_write_pending(log, reason=reason)
    else:
        await db.commit()
    logger.warning("Whether the dental system wrote a write it accepted is not known; left to the clinic's team",
                   extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "kind": write.kind})


# ------------------------------------------------------------------ sent again (the sweep)

def _due(now: datetime) -> list:
    """Writes to send again, or to read whether they were written, now: not given a turn in the last
    TRY_EVERY. Read: one found sent on an earlier try (CHECK), and a booking or change whose word has
    not come VERIFY_AFTER after it was sent (reviews, 2026-12-16: a booking, then a change, written
    whose word never reached FumiSync stayed Pending for good)."""
    return [or_(PracticeWrite.state.in_((RESEND, CHECK)),
                and_(PracticeWrite.state == PENDING, PracticeWrite.sent_at <= now - VERIFY_AFTER)),
            or_(PracticeWrite.turn_at.is_(None), PracticeWrite.turn_at <= now - TRY_EVERY)]


def _to_read(write: PracticeWrite, now: datetime) -> bool:
    return write.state == CHECK or (write.state == PENDING and _utc(write.sent_at) <= now - VERIFY_AFTER)


def _read_long_enough(write: PracticeWrite, now: datetime) -> bool:
    """Whether a write not known either way has been read for UNSURE_FOR past its visit's time."""
    return now >= _utc(write.starts_at) + UNSURE_FOR


def _last_turn():
    """When a write last had its turn; never: before every other."""
    return func.coalesce(PracticeWrite.turn_at, literal(NEVER, DateTime(timezone=True)))


async def any_due(db) -> bool:
    """Whether the sweep should ring the job that sends writes again (resend_due)."""
    return await db.scalar(select(PracticeWrite.id).where(*_due(_now())).limit(1)) is not None


async def let_go_of_old_words(db) -> None:
    """Words kept longer than KEEP: no write came to take them (the sweep)."""
    await db.execute(delete(PracticeWriteAnswer).where(PracticeWriteAnswer.received_at < _now() - KEEP)
                     .execution_options(synchronize_session=False))
    await db.commit()


async def resend_due(db, *, budget: float = RESEND_BUDGET) -> dict:
    """Clinics with a write the system said it did not write: sent again, each clinic under its
    lock, so its line is not booking the same appointment meanwhile. Its own job, rung by the sweep
    (review, 2026-12-16: inside the sweep, a slow clinic could take the sweep past its time limit,
    and the sweep's other work with it).

    Taken in turn: the clinics whose writes had their turn least recently first (never: first of
    all), then those waiting longest. Each clinic sends WRITES_PER_TURN at most, and no write is
    started once `budget` seconds have gone: the rest keep their place, first next time. A busy
    clinic (its line has its lock) gives its turn up: its writes go behind the others', none of
    them sent or counted (review, 2026-12-16: a busy clinic kept its place, and took it again at
    every sweep, while another waited)."""
    now = _now()
    clinic_ids = list(await db.scalars(
        select(PracticeWrite.clinic_id).where(*_due(now)).group_by(PracticeWrite.clinic_id)
        .order_by(func.min(_last_turn()), func.min(PracticeWrite.sent_at), PracticeWrite.clinic_id)
        .limit(CLINICS_PER_SWEEP)))
    await db.commit()
    until = time.monotonic() + budget
    done = busy = later = 0
    for clinic_id in clinic_ids:
        if time.monotonic() >= until:
            later += 1
            continue
        try:
            async with clinic_sync_lock(db, clinic_id):
                done += await resend_for_clinic(db, clinic_id, until=until)
        except ClinicBusyError:
            busy += 1
            await _give_turn_up(db, clinic_id)
        except Exception:  # one clinic's trouble never holds up the others
            await db.rollback()
            logger.exception("A clinic's unwritten writes could not be looked after",
                             extra={"clinic_id": str(clinic_id)})
    return {"clinics": len(clinic_ids), "settled": done, "busy": busy, "later": later}


async def _give_turn_up(db, clinic_id: UUID, *, wait: timedelta = TRY_EVERY) -> None:
    """A busy clinic's writes go behind the others': their turn is noted, nothing is sent, nothing
    counted, and they are due again `wait` from now. Rows its line has locked keep their place
    (skipped, never waited for)."""
    try:
        now = _now()
        mine = select(PracticeWrite.id).where(PracticeWrite.clinic_id == clinic_id, *_due(now)) \
            .with_for_update(skip_locked=True).scalar_subquery()
        await db.execute(update(PracticeWrite).where(PracticeWrite.id.in_(mine))
                         .values(turn_at=now + wait - TRY_EVERY).execution_options(synchronize_session=False))
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("A busy clinic's writes could not be moved behind the others'",
                         extra={"clinic_id": str(clinic_id)})


async def resend_for_clinic(db, clinic_id: UUID, *, until: float | None = None) -> int:
    """The caller holds the clinic's lock. How many writes it settled or sent again: WRITES_PER_TURN
    at most, those whose turn came longest ago first, none started after `until` (time.monotonic()).

    Each write is read again by its id before it is looked after: one write's trouble rolls the
    session back, which expires every row it had loaded, and reading an expired row in an async
    session raises (review, 2026-12-16: the next write, and the clinics after it, were never
    reached)."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    write_ids = list(await db.scalars(select(PracticeWrite.id).where(
        PracticeWrite.clinic_id == clinic_id, *_due(_now())).order_by(_last_turn(), PracticeWrite.sent_at)
        .limit(WRITES_PER_TURN)))
    await db.commit()
    if clinic is None or not write_ids:
        return 0
    system = None
    if not clinic.is_disabled:
        try:
            system = practice_system_for(clinic)
        except Exception:
            # Its settings are broken (a key missing, say): its writes take their turn and wait, not
            # counted as tries, so the clinic is not first again at every run while others wait
            # (review, 2026-12-16).
            logger.exception("A clinic's dental system could not be set up to send a write again",
                             extra={"clinic_id": str(clinic_id)})
            await db.rollback()
            await _give_turn_up(db, clinic_id, wait=SETUP_WAIT)
            return 0
    settled = 0
    for write_id in write_ids:
        if until is not None and time.monotonic() >= until:
            break  # out of time: the rest keep their place, first next time
        try:
            await reload_expired(db, clinic)
            write = await db.get(PracticeWrite, write_id, populate_existing=True)
            if write is None or not (write.state == RESEND or _to_read(write, _now())):
                await db.commit()  # settled meanwhile, by a word from the system
                continue
            write.turn_at = _now()  # saved now: whatever comes of the try, it goes behind the others
            await db.commit()
            if write.state != RESEND:
                if system is None and _read_long_enough(write, _now()):
                    await _unsure(db, clinic, write)
                    settled += 1
                elif system is None:  # switched off: not read; its word may still come
                    _look_again(write, _now())
                    await db.commit()
                else:
                    settled += await _check_written(db, clinic, system, write.id)
            elif system is None:  # switched off: nothing is sent again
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
    is not known to have reached the system yet; the next turn tries.

    In this order (review, 2026-12-16): what shows it was done already (a booking sent again on an
    earlier try, found by the stuck-operations check; the dental system has it; a change's word
    that came meanwhile), before the visit's time stops anything new being sent (a booking written
    was failed at its time, its word unread); the appointment read is the one asked for, and the
    same patient's, before anything is sent on it (an answer about another appointment would have
    cancelled one and booked the other's patient); a newer decision stands (a change made or a
    booking cancelled elsewhere is never overwritten); and the booking to send again is whole
    before anything is cancelled (_book_again).

    The visit's time is the system's, once it is read (review, 2026-12-17; _follows): a booking
    moved there to a time now past was cancelled and booked again, and one moved later was failed
    at its old time. Until then, and for a change, it is FumiSync's record of it."""
    started = _now()  # the system's word on what is sent below comes after this
    late = _utc(write.starts_at) <= started  # the visit has started: nothing new is sent
    if not await _still(db, write, RESEND):
        await db.commit()
        return False  # settled by the system's word since its turn began
    if write.kind == CREATE:
        found = await _sent_before(db, clinic, system, write, started)
        if found is not None:
            return found
    elif late:
        # A change whose visit has started: NexHealth said it did not write it, and takes nothing
        # once the visit has started, so no read can tell more (its confirmation, kept meanwhile,
        # can). In doubt (the word may have been an older change's), read until known (_check_later).
        if await _word_came(db, clinic, write):
            return True
        # A newer change of the appointment, taken from the dental system since, stands: nobody
        # is told this one failed (review, 2026-12-17: an appointment moved later there was failed
        # at this change's time). One still waiting in the clinic's line is taken first.
        if await _taken_since(db, clinic, write):
            return await _superseded(db, clinic, write)
        if await _change_in_line(db, clinic, write):
            return await _wait_for_the_line(db)
        if write.older_unanswered or _older_may_say(write, None):
            return await _check_later(db, write)
        await _not_written(db, clinic, write, why=TIMED_OUT, answer=None)
        return True
    try:
        row = await _read(db, system, write)
    except (_NotTheOne, *CANNOT_ASK) as exc:
        if isinstance(exc, _NotTheOne):
            logger.error("The dental system answered a read of an appointment with another; nothing was sent",
                         extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "error": str(exc)})
        if late:
            # Whether the dental system has it after all is not known: read until it is, never
            # failed for an answer that did not come (review, 2026-12-16).
            return await _check_later(db, write)
        await db.commit()
        return False
    await _follows(db, write, row)
    if not await _still(db, write, RESEND):
        await db.commit()
        return False  # settled by the system's word while it was read
    if write.kind == CREATE and row is not None and row.get("foreign_id") and not _ours_cancelled(write, row):
        if (write.sent or {}).get(CANCEL) == CONFIRMED:
            # Cancelled by FumiSync, and active again, written: someone made it so. A cancel of it
            # from here on is the clinic's (review, 2026-12-17: it was hidden from the CRM for good).
            write.sent = _undone(write.sent)
        await _written(db, clinic, write, answer=write.answer or "foreign_id")  # in the dental system after all
        return True
    if write.kind == CHANGE and await _word_came(db, clinic, write):
        return True
    if write.kind == CREATE:
        late = _utc(write.starts_at) <= _now()  # as the system has the booking now
    if late:
        await _not_written(db, clinic, write, why=TIMED_OUT, answer=None)
        return True
    cancel = (write.sent or {}).get(CANCEL) if write.kind == CREATE else None
    if cancel == ASKED and (row is None or row.get("cancelled") is True):
        # FumiSync asked for its cancel, the answer never came, and it is cancelled (or gone) now:
        # whose cancel it was cannot be told, so nothing is booked over it (review, 2026-12-16).
        return await _not_sent_over(db, clinic, write, WHOSE_CANCEL)
    if row is None and cancel != CONFIRMED:
        # (One FumiSync cancelled is booked from what was saved: the system may drop it.) Missing
        # for a moment, as a system may say of one just made, is not gone (review, 2026-12-16).
        if not await _missing_for_good(db, write):
            return False
        await _not_written(db, clinic, write, why=GONE, answer=None)
        return True
    await _found(db, write, row)
    newer = await _newer_than(db, clinic, write, row)
    if newer is not None:
        return await newer
    doubt = bool(write.older_unanswered)  # not known to have failed: sent again to be sure, not counted
    if write.resends >= RESENDS and not doubt:
        await _not_written(db, clinic, write, why=NOT_TAKEN, answer=None)
        return True
    key, first_sent = None, started
    try:
        if write.kind == CREATE:
            new_id, key, first_sent = await _book_again(db, clinic, system, write, row)
        else:
            # A change sets fixed values: sent twice, it does no harm.
            await system.client.update_appointment(write.apt_num, _change_body(write))
            new_id = None
    except ReconciliationRequired:
        # A booking sent again whose answer was lost: nothing is sent until the stuck-operations
        # check reads the dental system (reconciliation_checks). Found there, the next turn takes
        # its id from the journal (_sent_before); not there, it is sent again.
        await reload_expired(db, clinic, write)
        await db.commit()
        return False
    except _Incomplete:
        await reload_expired(db, clinic, write)
        await _not_written(db, clinic, write, why=INCOMPLETE, answer=None)
        return True
    except _SettledMeanwhile:
        await reload_expired(db, clinic, write)
        await db.commit()
        return False
    except _TooLate:
        await reload_expired(db, clinic, write)
        await _not_written(db, clinic, write, why=TIMED_OUT, answer=None)
        return True
    except _CancelNotSent as not_sent:
        # FumiSync's cancel never reached the system: the booking is as it was. Nothing is noted as
        # asked (review, 2026-12-17: a cancel made there afterwards could not be told from FumiSync's
        # own), and the system's words kept while it was being cancelled are its own again.
        await reload_expired(db, clinic, write)
        write.sent = {name: value for name, value in write.sent.items() if name != CANCEL}
        if not_sent.before is not None:
            write.sent = {**write.sent, CANCEL: not_sent.before}
        await db.commit()
        await _take_kept(db, clinic, write, since=None)
        await db.commit()
        return False
    except _NotCancelled:
        # The booking stands: the system's word on it, kept while it was being cancelled, is its
        # own again, and a confirmation among them means it was written after all.
        await reload_expired(db, clinic, write)
        write.sent = {**write.sent, CANCEL: REFUSED}
        await db.commit()
        await _take_kept(db, clinic, write, since=None)
        if await _still(db, write, RESEND):
            await _not_written(db, clinic, write, why=NOT_CANCELLED, answer=None)
        else:
            await db.commit()
        return True
    except _NotTheOne as exc:  # the read after a cancel answered with another appointment: asked again
        await reload_expired(db, clinic, write)
        logger.error("The dental system answered a read of an appointment with another; nothing was sent",
                     extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "error": str(exc)})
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
    await _sent(db, clinic, system, write, started=started, doubt=doubt, new_id=new_id, key=key,
                first_sent=first_sent)
    return True


async def _sent_before(db, clinic: RegisteredClinics, system, write: PracticeWrite, started: datetime) -> bool | None:
    """A booking sent again on an earlier try whose answer was lost, as the journal has it now. Found
    by the stuck-operations check: taken up (_sent), whatever the time, as it is in the system
    already. Not known yet: nothing more is sent until the check settles it (False). None: none was
    sent, or it was found not made."""
    key = _resend_key(clinic, write)
    operation = await ExternalOperations(db).get(key)
    if operation is None:
        return None
    if operation.state in NOT_KNOWN:
        await db.commit()
        return False
    result = decode_json_secret(operation.result_encrypted) if operation.state in DONE else None
    new_id = exact_id(result.get("AptNum")) if isinstance(result, dict) else None
    if new_id is None:
        return None
    first_sent = _utc(operation.created_at) if operation.created_at else started
    await _sent(db, clinic, system, write, started=started, doubt=bool(write.older_unanswered), new_id=new_id,
                key=key, first_sent=first_sent, found=True)
    return True


async def _sent(db, clinic: RegisteredClinics, system, write: PracticeWrite, *, started: datetime, doubt: bool,
                new_id: int | None, key: str | None, first_sent: datetime, found: bool = False) -> None:
    """Sent again (or found sent, by the stuck-operations check): Pending again, for its word.

    A booking sent again is the appointment from now on (review, 2026-12-16: one booked where it
    had been moved kept the old visit's time, and was failed at it): its id, its time and chair (as
    booked: sent[REBOOK]), and the visit's time it must be written by all follow it, in one commit.
    Booked somewhere else than FumiSync's record of it, the clinic's line takes it as the dental
    system's change (_to_the_line), so FumiSync's record and the CRM follow by the line's own rules."""
    if not await _still(db, write, RESEND):
        if new_id is None:
            await db.commit()
            return  # a change sent again whose word settled it meanwhile: that stands
        # (A booking's word waits while it is being booked again: _cancelling.)
        logger.error("A booking sent again was settled meanwhile; FumiSync follows the new booking",
                     extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "new_apt_num": new_id})
    if doubt:
        # The older writes' words were made before this send reached the system: dated before it,
        # or within the clocks' difference after it. Those may still be on their way, so until
        # then a failure is still in doubt (_older_may_say); after, every word is its own.
        write.older_unanswered = 0
        write.doubt_until = write.doubt_until or _now() + CLOCKS  # from its answer: a slow one never shortens it
    else:
        write.resends += 1
    moved = None
    if new_id is not None:
        saved = (write.sent or {}).get(REBOOK)
        booked = decode_json_secret(saved) if saved else None
        await _moved_to(db, clinic, write, new_id)
        # What was noted of the booking it replaces (what to book, its cancel, missing) is not the new one's.
        write.sent = {name: value for name, value in write.sent.items() if name not in (REBOOK, CANCEL, MISSING)}
        moved = _now_booked(write, booked)
    if key is not None:
        await ExternalOperations(db).mark_applied(key)  # with the records that follow the new booking
    # A booking found by the stuck-operations check was sent on an earlier try: its word may have
    # come since then, and was kept for its new id (review, 2026-12-16: only those since this try
    # were taken, and the booking stayed Pending though it was written).
    write.state, write.sent_at = PENDING, min(started, first_sent)
    log = await db.get(AppointmentSyncLog, write.sync_log_id) if write.sync_log_id is not None else None
    if log is not None:
        await AppointmentSyncLogService(db).mark_write_pending(
            log, reason=_pending_reason(practice_system_name(clinic), write.kind, again=True, doubt=doubt))
    else:
        await db.commit()
    if moved is not None:
        await _to_the_line(db, clinic, system, moved)
    # Its word may have come while it was being sent: a booking's new id is its own, so every word
    # kept for it is about it; a change takes those since it was sent.
    await _take_kept(db, clinic, write, since=None if write.kind == CREATE else started)
    if new_id is not None and (found or first_sent < started - CLOCKS):
        # Its word may have come and gone before it was found (kept an hour: KEEP), or never come
        # through: read until it is known (review, 2026-12-16: one left Pending for good).
        await _check_written(db, clinic, system, write.id)


async def _check_written(db, clinic: RegisteredClinics, system, write_id: UUID) -> bool:
    """A write whose word may have been missed (a booking found sent on an earlier try, or a word
    overdue): read, never sent (reviews, 2026-12-16). Whether it is settled.

    Only what the read shows for sure settles it: a booking's foreign id (written); a booking still
    without one once its visit has started (timed out: nothing writes it after); a change the
    system shows set back to as it was before, once its visit has started (timed out); a newer
    change FumiSync took from the dental system meanwhile (superseded); an appointment the system
    says it has not, for GONE_AFTER (gone). A change the system shows is not known to be written
    by that alone (the system shows what it accepted before its server writes it). Anything else,
    or no answer at all, is not known: read again (_look_again), until UNSURE_FOR past the visit's
    time, then left to the clinic's team (_unsure), never failed for it (review, 2026-12-16: NexHealth
    out of reach at the visit's time failed a booking that may have been written). Its word, should
    it come, settles it at any time, even after. (A newer decision FumiSync took meanwhile, from the
    dental system, stands first: a booking cancelled or a change made there.)"""
    write = await db.get(PracticeWrite, write_id, populate_existing=True)
    if write is None or write.state not in (PENDING, CHECK):
        await db.commit()
        return False
    if await _taken_since(db, clinic, write):
        return await _superseded(db, clinic, write)
    known = True
    try:
        row = await _read(db, system, write)
    except (_NotTheOne, *CANNOT_ASK) as exc:
        if isinstance(exc, _NotTheOne):
            logger.error("The dental system answered a read of an appointment with another",
                         extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num, "error": str(exc)})
        known, row = False, None
    await _follows(db, write, row)
    if not await _still(db, write, PENDING, CHECK):
        await db.commit()
        return False  # settled by the system's word while it was read
    now = _now()
    if known and row is None:
        if await _missing_for_good(db, write):
            await _not_written(db, clinic, write, why=GONE, answer=None)
            return True
    elif known:
        await _found(db, write, row)
        shows = _read_shows(write, row, started=_utc(write.starts_at) <= now)
        if shows == WRITTEN:
            await _written(db, clinic, write, answer="foreign_id")
            return True
        if shows == TIMED_OUT:
            await _not_written(db, clinic, write, why=TIMED_OUT, answer=None)
            return True
    if _read_long_enough(write, now):
        await _unsure(db, clinic, write)
        return True
    write.state = CHECK
    _look_again(write, now)
    await db.commit()
    return False


def _read_shows(write: PracticeWrite, row: dict, *, started: bool) -> str | None:
    """What the appointment as the system has it shows for sure: WRITTEN, TIMED_OUT, or None (not
    known). A change's record set back is not taken as a failure before its visit: the record may
    not show what was accepted until the server writes it."""
    if write.kind == CREATE:
        if row.get("foreign_id") and not _ours_cancelled(write, row):
            return WRITTEN
        return TIMED_OUT if started else None
    if started and not _shows(write, row) and _as_before(write, row):
        return TIMED_OUT
    return None


def _ours_cancelled(write: PracticeWrite, row: dict) -> bool:
    """A booking the system shows cancelled after FumiSync asked it to cancel it, to book it again:
    written before the cancel reached it or not, the patient is not booked by it."""
    return row.get("cancelled") is True and (write.sent or {}).get(CANCEL) in CANCELLING


async def _check_later(db, write: PracticeWrite) -> bool:
    """Not known whether the dental system wrote it, and nothing more can be sent: read until it is
    known, as one whose word may have been missed (_check_written). Not settled."""
    write.state = CHECK
    _look_again(write, _now())
    await db.commit()
    return False


def _look_again(write: PracticeWrite, now: datetime) -> None:
    """When a write whose word has not come is read next: CHECK_EVERY at first, then half as long
    again as it has waited (fewer reads for a server off for days), CHECK_AT_MOST at most; just
    after its visit starts, when a booking is known either way; and UNSURE_FOR past it, the last."""
    waited = now - _utc(write.sent_at)
    at = now + min(max(CHECK_EVERY, waited / 2), CHECK_AT_MOST)
    starts = _utc(write.starts_at)
    for moment in (starts + CLOCKS, starts + UNSURE_FOR):
        if now < moment < at:
            at = moment
            break
    write.turn_at = at - TRY_EVERY  # due at `at` (_due)


async def _missing_for_good(db, write: PracticeWrite) -> bool:
    """The system says it has no such appointment: gone only once it has said so for GONE_AFTER
    (review, 2026-12-16: a booking just made, missing for a moment, was failed for good)."""
    since = _moment((write.sent or {}).get(MISSING))
    if since is None:
        write.sent = {**write.sent, MISSING: utc_text(_now())}
        await db.commit()
        return False
    return _now() - since >= GONE_AFTER


async def _follows(db, write: PracticeWrite, row: dict | None) -> None:
    """A booking's visit is when the system shows it now: moved there since FumiSync sent it, the
    time it must be written by moves with it, saved (review, 2026-12-17: FumiSync kept the time it
    had sent, so a booking moved earlier was cancelled and booked again after its visit had ended,
    and one moved later was failed while its visit was still to come). A change keeps its own: the
    time it sets."""
    shown = _moment(row.get("start_time")) if write.kind == CREATE and row is not None else None
    if shown is not None and shown != _utc(write.starts_at):
        write.starts_at = shown
        await db.commit()


async def _found(db, write: PracticeWrite, row: dict | None) -> None:
    if row is not None and MISSING in (write.sent or {}):
        write.sent = {name: value for name, value in write.sent.items() if name != MISSING}
        await db.commit()


async def _read(db, system, write: PracticeWrite) -> dict | None:
    """The appointment as the system has it, made sure to be the one asked for (review, 2026-12-16:
    an answer about another appointment was taken as this one's): its id, the clinic's location
    and the write's patient, when each is known. None: not there."""
    try:
        row = await system.client.appointment(write.apt_num)
    except NotFound:
        return None
    if not isinstance(row, dict) or exact_id(row.get("id")) != write.apt_num:
        raise _NotTheOne("another appointment's id")
    if _elsewhere(system, row):
        raise _NotTheOne("another location's appointment")
    patient = await _patient_of(db, write)
    if patient is not None and exact_id(row.get("patient_id")) != patient:
        raise _NotTheOne("another patient's appointment")
    if row.get("deleted") is True:
        return None
    return row


def _elsewhere(system, row: dict) -> bool:
    """Whether what the system answered names another location than the clinic's. Not said, or the
    clinic's not known: no."""
    location, ours = exact_id(row.get("location_id")), getattr(system.client, "location_id", None)
    return location is not None and isinstance(ours, int) and location != ours


async def _patient_of(db, write: PracticeWrite) -> int | None:
    """The write's patient, as the dental system numbers them. None: not known."""
    if write.appointment_id is None:
        return None
    return exact_id(await db.scalar(select(Patients.pat_num).join(Appointments, Appointments.pat_id == Patients.id)
                                    .where(Appointments.id == write.appointment_id).limit(1)))


async def _word_came(db, clinic: RegisteredClinics, write: PracticeWrite) -> bool:
    """A change waiting to be sent again whose word came meanwhile (kept: its write was not waiting
    for one then): the appointment showing what it sent, after the system said it was not written.
    Written after all (review, 2026-12-16: it was sent again over its own confirmation)."""
    now = _now()
    words = (await db.scalars(select(PracticeWriteAnswer).where(
        PracticeWriteAnswer.clinic_id == clinic.id, PracticeWriteAnswer.apt_num == write.apt_num,
        PracticeWriteAnswer.kind == CHANGE,
        or_(PracticeWriteAnswer.result.is_(None), PracticeWriteAnswer.result == "complete"),  # as _settle reads them
        PracticeWriteAnswer.received_at >= now - KEEP))).all()
    came = [word for word in words if isinstance(word.shown, dict) and _shows(write, word.shown)
            and _about(write, _utc(word.happened_at) if word.happened_at else None)]
    patient = await _patient_of(db, write) if came else None
    came = [word for word in came if patient is None or word.shown.get("patient_id") is None
            or exact_id(word.shown.get("patient_id")) == patient]
    if not came:
        return False
    for word in came:
        await db.delete(word)
    await _written(db, clinic, write, answer="appointment_updated")
    return True


async def _newer_than(db, clinic: RegisteredClinics, write: PracticeWrite, row: dict):
    """Before a change is sent again: is there a newer change of the appointment it would overwrite
    (review, 2026-12-16: a front-desk move made while it waited was overwritten by the old change)?
    None: no, send it. Otherwise what settles the write instead (to await):

    - FumiSync has taken a newer change of it since, from the dental system (its record of the
      appointment no longer shows this change; a newer one from the CRM would have replaced this
      write): that one stands, and the CRM shows it too. Superseded, nobody needs telling.
    - A change of it from the dental system waits in the clinic's line, not taken yet: this one
      waits its next turn (False), by when the line has taken it, and the first case decides.
    - The system shows the appointment changed, to something else, after it said this change
      was not written (its record may be set back as it says so), and no such change has come:
      which should win cannot be told, so it is not sent over it. Not written, and the clinic's
      team checks it (CHANGED_THERE).
    - A booking FumiSync cancelled, to book it again, that the system shows active again: someone
      made it so. Not cancelled a second time, nothing booked over it (_active_again)."""
    if await _taken_since(db, clinic, write):
        # (FumiSync's own cancel, to book again, never reaches its record: cancelled_to_book_again.
        # Cancelled there all the same, it is someone's newer decision, and stands; review, 2026-12-16.)
        return _superseded(db, clinic, write)
    if await _change_in_line(db, clinic, write):
        return _wait_for_the_line(db)
    if write.kind == CREATE:
        if (write.sent or {}).get(CANCEL) == CONFIRMED:
            if row is not None and row.get("cancelled") is not True:
                return _active_again(db, clinic, write)
            return None  # cancelled by FumiSync, to book it again: its own decision
        if row is not None and row.get("cancelled") is True:
            return _not_sent_over(db, clinic, write, CANCELLED_THERE)  # never booked again (review, 2026-12-16)
        return None
    if row is None or _shows(write, row):
        return None
    as_before = _as_before(write, row)
    if as_before is None:  # a change saved before what it changed was noted: by when the system changed it
        changed = _moment(row.get("updated_at"))
        told = max(_utc(write.sent_at), _utc(write.answered_at) if write.answered_at else NEVER)
        as_before = changed is None or changed <= told + CLOCKS + SAME_MOMENT
    return None if as_before else _not_sent_over(db, clinic, write, CHANGED_THERE)


async def _change_in_line(db, clinic: RegisteredClinics, write: PracticeWrite) -> bool:
    """Whether a change of the appointment from the dental system waits in the clinic's line."""
    from app.services import clinic_line  # it uses this module
    return await db.scalar(select(InboundEvent.id).where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.origin == PRACTICE,
        InboundEvent.event_id == clinic_line.line_key(write.apt_num),
        InboundEvent.processing_status.in_(clinic_line.WAITING)).limit(1)) is not None


async def _wait_for_the_line(db) -> bool:
    await db.commit()
    return False


async def _not_sent_over(db, clinic: RegisteredClinics, write: PracticeWrite, why: str) -> bool:
    await _not_written(db, clinic, write, why=why, answer=None)
    return True


async def _active_again(db, clinic: RegisteredClinics, write: PracticeWrite) -> bool:
    """FumiSync's cancel of the booking was confirmed, and the system shows it active again: someone
    made it so since, and may have moved it (review, 2026-12-17: the sweep, stopped between its
    cancel and booking again, cancelled it a second time and booked it where it had been before).
    Their decision stands: nothing is cancelled, nothing booked, and the clinic's team checks it.

    The cancel is FumiSync's no longer (UNDONE), and what was saved to book is dropped: the system's
    words kept while it was cancelled are the booking's own again (written, should one say so, now
    or later: _written_late), and a cancel of it from here on is the clinic's
    (cancelled_to_book_again)."""
    write.sent = _undone(write.sent)
    await db.commit()
    await _take_kept(db, clinic, write, since=None)
    if await _still(db, write, RESEND):
        await _not_written(db, clinic, write, why=ACTIVE_AGAIN, answer=None)
    else:
        await db.commit()
    return True


def _undone(sent: dict) -> dict:
    """What is noted of a booking whose cancel by FumiSync no longer stands: the cancel UNDONE, and
    what was saved to book in its place dropped."""
    return {**{name: value for name, value in sent.items() if name != REBOOK}, CANCEL: UNDONE}


async def _taken_since(db, clinic: RegisteredClinics, write: PracticeWrite) -> bool:
    """Whether FumiSync's record of the appointment (what both systems last agreed on) no longer
    shows this change: its time, or whether it is cancelled; for a booking, that it was cancelled.
    Not known: False."""
    local = await db.scalar(select(Appointments).where(
        Appointments.clinic_id == clinic.id, Appointments.AptNum == write.apt_num).limit(1))
    if local is None:
        return False
    if write.kind == CREATE:
        return local.status == BROKEN
    cancelled = bool(write.sent.get("cancelled"))
    if (local.status == BROKEN) != cancelled:
        return True
    if cancelled:
        return False
    tz = zone(clinic.clinic_timezone)
    for sent_key, there in (("start", local.start_time), ("end", local.end_time)):
        sent = _moment(write.sent.get(sent_key))
        try:
            kept = datetime.strptime((there or "").strip(), DATETIME_FORMAT).replace(tzinfo=tz)
        except ValueError:
            return False
        if sent is None or abs(sent - _utc(kept)) > SAME_MOMENT:
            return True
    return False


async def _superseded(db, clinic: RegisteredClinics, write: PracticeWrite) -> bool:
    system = practice_system_name(clinic)
    write.state, write.answer, write.settled_at = WRITTEN, SUPERSEDED, _now()
    log = await db.get(AppointmentSyncLog, write.sync_log_id) if write.sync_log_id is not None else None
    if write.kind == CREATE:
        reason = (f"Not booked in {system} again: the appointment was cancelled in {system} after this booking was "
                  f"sent, and that stands (the CRM shows it too).")
    else:
        reason = (f"Not sent to {system} again: the appointment was changed in {system} after this change was "
                  f"sent, and that newer change stands (the CRM shows it too).")
    if log is not None:
        await AppointmentSyncLogService(db).mark_write_superseded(log, reason=reason)
    else:
        await db.commit()
    logger.info("A change not written was not sent again: a newer change of the appointment stands",
                extra={"clinic_id": str(clinic.id), "apt_num": write.apt_num})
    return True


def _resend_key(clinic: RegisteredClinics, write: PracticeWrite) -> str:
    """The journal's key for the booking sent again: as the clinic line's own bookings
    (appointment_create:<clinic>:<hash>), so the stuck-operations check settles it the same way."""
    return f"appointment_create:{clinic.id}:{hash_lookup(f'practice_write:{write.id}:resend:{write.resends + 1}')}"


async def _book_again(db, clinic: RegisteredClinics, system, write: PracticeWrite,
                      row: dict | None) -> tuple[int, str, datetime]:
    """Cancel the booking the system did not write, then book it again as it was: (its new id, the
    journal's key, when the booking was first sent). Cancelled first (the one change NexHealth
    takes before a booking is written): NexHealth's support may run a failed write again later,
    and both would then be in the dental system. The booking goes through the journal
    (external_operations), like the clinic line's own: an answer lost on the way back never books
    the patient twice (review, 2026-12-16).

    Nothing is cancelled before the booking to send again is known to be whole, and saved on the
    write (sent["rebook"], encrypted: it may hold the appointment's note): a booking missing a
    dentist was cancelled and never booked again, and a stop between the two left nothing to book
    it from (review, 2026-12-16). Once FumiSync's cancel is confirmed, every try books from what was
    saved, so the request, and its journal key, stay the same, even once the system no longer
    shows the cancelled booking. Until then, the booking as the system shows it now is what is
    sent again, saved anew: moved since a try that stopped before its cancel was confirmed, it is
    booked where it was moved to, never back where it was (review, 2026-12-16).

    The cancel is confirmed only by the system's answer saying the booking is cancelled, or, its
    answer not saying, by reading it so; answered not cancelled, nothing is booked again
    (_NotCancelled; review, 2026-12-16: an answer of "cancelled": false was taken as done, and
    both bookings could then be written). The new booking's answer must be about the patient
    booked, at the clinic's location, before its id is taken (_same_booking).

    Nothing is cancelled or booked for a visit that has started, as the booking to send again has
    it (_TooLate; review, 2026-12-17). A cancel that never left FumiSync's server is not noted as
    asked (_CancelNotSent): a cancel made in the system afterwards is then someone else's for sure.
    (Called only once a confirmed cancel is known to stand: _newer_than.)"""
    saved = (write.sent or {}).get(REBOOK) if (write.sent or {}).get(CANCEL) == CONFIRMED else None
    appt = decode_json_secret(saved) if saved else None
    if appt is None:
        if row is None:
            raise _Incomplete("The booking to send again is no longer in the system")
        appt = {key: row.get(key) for key in ("patient_id", "provider_id", "operatory_id", "start_time", "end_time")}
        if row.get("note"):
            appt["note"] = row["note"]
    ids = {key: exact_id(appt.get(key)) for key in ("patient_id", "provider_id", "operatory_id")}
    if None in ids.values():  # missing, or not a record number (0, "abc", 7.5): never sent as one
        raise _Incomplete("The booking to send again is missing its patient, dentist or chair")
    appt = {**appt, **ids}
    tz = zone(clinic.clinic_timezone)
    start, end = _moment(appt.get("start_time")), _moment(appt.get("end_time"))
    if start is None or end is None or end <= start:
        raise _Incomplete("The booking to send again has no time FumiSync can read, or no length")
    if start <= _now():
        raise _TooLate()
    # Still to send again, held, as the cancel is noted: the system's word that came meanwhile has
    # settled it, or waits from here (kept: _cancelling) until FumiSync's cancel is known.
    if not await _still(db, write, RESEND):
        raise _SettledMeanwhile()
    if not saved:
        write.sent = {**write.sent, REBOOK: encrypt_json_secret(appt)}  # saved before anything is cancelled
    cancel = row is not None and row.get("cancelled") is not True
    noted_before = write.sent.get(CANCEL)
    if cancel:
        # Asked, then confirmed once the system answers (review, 2026-12-16: a cancel that never
        # reached the system was taken for one made, and a booking someone else cancelled since
        # was booked again). Only a confirmed one is FumiSync's own (_send_again, _newer_than).
        write.sent = {**write.sent, CANCEL: ASKED}
    await db.commit()
    if cancel:
        try:
            answer = await system.client.update_appointment(write.apt_num, {"cancelled": True})
        except NotFound as exc:  # gone for a moment, or for good: not known yet (the next turn reads it)
            raise UnexpectedAnswer("The booking to cancel was not found: whether it is cancelled is not known") \
                from exc
        except RequestRefused as exc:
            raise _NotCancelled("The system refused to cancel the booking") from exc
        except RequestNotSent as exc:
            raise _CancelNotSent(noted_before) from exc
        await _cancel_confirmed(db, system, write, answer)
        write.sent = {**write.sent, CANCEL: CONFIRMED}
    # In the core's words, as the clinic line keeps its bookings: what the check looks for.
    request = {"patient_id": appt["patient_id"], "chair": appt["operatory_id"],
               "start": start.astimezone(tz).strftime(DATETIME_FORMAT),
               "end": end.astimezone(tz).strftime(DATETIME_FORMAT),
               "status": SCHEDULED, "note": appt.get("note"), "replaces": write.apt_num}

    async def create():
        created = await system.client.create_appointment({key: value for key, value in appt.items()})
        new_id = exact_id(created.get("id") if isinstance(created, dict) else None)
        if new_id is None:  # it may have booked: unknown, not refused
            raise UnexpectedAnswer("The system answered the booking sent again without its id")
        _same_booking(system, created, appt)
        return {"AptNum": new_id}

    key = _resend_key(clinic, write)
    await db.commit()  # the journal commits: nothing else may be waiting in the session
    journal = ExternalOperations(db)
    result = await journal.execute(key=key, resource_id=write.id, action="appointment_create",
                                   request=request, call=create)
    operation = await journal.get(key)
    first_sent = _utc(operation.created_at) if operation is not None and operation.created_at else _now()
    return int(result["AptNum"]), key, first_sent


def _now_booked(write: PracticeWrite, booked) -> dict | None:
    """The write follows the booking as it was sent again (sent[REBOOK]): its time, chair and the
    visit's time it must be written by. The booking, as the system has it, for the clinic's line
    when it was booked elsewhere than the write had it; None when not (or not known)."""
    if not isinstance(booked, dict):
        return None
    start, end = _moment(booked.get("start_time")), _moment(booked.get("end_time"))
    if start is None or end is None:
        return None
    elsewhere = not _same_slot(write.sent, booked)
    write.starts_at = start
    write.sent = {**write.sent, "start": utc_text(start), "end": utc_text(end),
                  "chair": exact_id(booked.get("operatory_id"))}
    if not elsewhere:
        return None
    return {"id": write.apt_num, "patient_id": booked.get("patient_id"), "provider_id": booked.get("provider_id"),
            "operatory_id": booked.get("operatory_id"), "start_time": booked.get("start_time"),
            "end_time": booked.get("end_time"), "cancelled": False}


async def _to_the_line(db, clinic: RegisteredClinics, system, row: dict) -> None:
    """A booking sent again where the dental system had it moved to: the clinic's line takes it as
    the system's change, as NexHealth's webhook gives one (installed_webhooks), and FumiSync's
    record and the CRM follow it. Should that fail, the write stands; the line's read of the
    system every 30 minutes still finds it."""
    from app.integrations.practice.nexhealth.adapter import as_event  # the writes' system
    from app.services.practice_webhook_service import accept_practice_changes  # it uses this module
    location = getattr(system.client, "location_id", None)
    if isinstance(location, int):
        row = {**row, "location_id": location}
    try:
        await accept_practice_changes(db, clinic, events=[as_event(row, zone(clinic.clinic_timezone))],
                                      reader=practice_events_for(practice_provider(clinic)))
    except Exception:
        await db.rollback()
        logger.exception("A booking sent again where it had been moved could not be handed to the clinic's line",
                         extra={"clinic_id": str(clinic.id), "apt_num": row.get("id")})


async def cancelled_to_book_again(db, clinic: RegisteredClinics, change) -> bool:
    """Whether a change from the dental system (PracticeChange) is FumiSync's own cancel of a booking
    the system did not write, made to book it again (_book_again), or any change of the booking it
    replaced since: not the clinic's decision, so nothing for the CRM (review, 2026-12-16: the clinic
    line took it as the appointment cancelled, cancelled it in the CRM, and the sweep then booked it
    again). Asked before a change joins the line, and again when its turn comes. Of a booking being
    cancelled, only a cancel or a deletion (a move made before FumiSync cancelled it is the clinic's,
    and the booking sent again is booked where it was moved); of one replaced, any change: the
    booking sent again is the appointment now.

    Only a cancel the system confirmed is FumiSync's own (review, 2026-12-17: one only asked for,
    its answer never come, hid a cancel the front desk made, and the CRM kept the visit on). One
    asked for and not confirmed is nobody's: it joins the line, and when its turn comes it is
    FumiSync's if confirmed by then (the sweep and the line never work a clinic at once), and the
    clinic's if not: the system shows the appointment cancelled, FumiSync books nothing over it
    (WHOSE_CANCEL), and the CRM follows what the system shows."""
    apt_num = exact_id(getattr(change, "appointment_id", None))
    if apt_num is None:
        return False
    leaving = _leaving(change)
    return any(write.replaced == apt_num or (leaving and write.apt_num == apt_num
                                             and (write.sent or {}).get(CANCEL) == CONFIRMED)
               for write in await _bookings_about(db, clinic, apt_num))


async def cancel_to_read_first(db, clinic: RegisteredClinics, change) -> bool:
    """Whether a cancel from the dental system is of a booking FumiSync cancelled itself, to book it
    again, that was made active again since (UNDONE). The message of FumiSync's own cancel can still
    come after that (NexHealth sends one again that was not answered, as while FumiSync was down),
    and it reads the same as a cancel made since. So the clinic's line takes neither on its word:
    it reads the appointment as the system shows it now (clinic_line._apply_practice_event), and
    only one still cancelled there reaches the CRM."""
    apt_num = exact_id(getattr(change, "appointment_id", None))
    if apt_num is None or not _leaving(change):
        return False
    return any(write.apt_num == apt_num and (write.sent or {}).get(CANCEL) == UNDONE
               for write in await _bookings_about(db, clinic, apt_num))


def _leaving(change) -> bool:
    """A change that takes the appointment off the schedule: cancelled, deleted, or no longer one
    the core syncs."""
    return bool(getattr(change, "deleted", False)) or getattr(change, "status", None) in (BROKEN, None)


async def _bookings_about(db, clinic: RegisteredClinics, apt_num: int) -> list[PracticeWrite]:
    """The clinic's bookings sent with this id, or sent again in its place."""
    return list((await db.scalars(select(PracticeWrite).where(
        PracticeWrite.clinic_id == clinic.id, PracticeWrite.kind == CREATE,
        or_(PracticeWrite.apt_num == apt_num, PracticeWrite.replaced == apt_num)))).all())


async def _cancel_confirmed(db, system, write: PracticeWrite, answer) -> None:
    """Returns once the system has the booking cancelled. Its answer saying so, about this booking,
    is enough; saying it is not, or a read after it showing it is not, is a no (_NotCancelled). Not
    known (no answer that says, and the read fails or finds nothing): it stays asked, and nothing
    is booked this turn (UnexpectedAnswer: the next turn reads it again, _send_again).

    An answer with this booking's id that names another location or another patient is about
    neither for sure (_NotTheOne; review, 2026-12-17: it was taken as this booking cancelled, and
    the patient booked again): nothing is booked this turn, and the next reads the booking."""
    said = None
    if isinstance(answer, dict) and exact_id(answer.get("id")) == write.apt_num:
        if _elsewhere(system, answer):
            raise _NotTheOne("the cancel was answered with another location's appointment")
        given = answer.get("patient_id")
        patient = await _patient_of(db, write) if given is not None else None
        if patient is not None and exact_id(given) != patient:
            raise _NotTheOne("the cancel was answered with another patient's appointment")
        said = answer.get("cancelled")
    if said is True:
        return
    if said is False:
        raise _NotCancelled("The system answered the cancel with the booking not cancelled")
    row = await _read(db, system, write)  # _NotTheOne, or one it cannot ask: not known
    if row is None:
        raise UnexpectedAnswer("The booking cancelled cannot be read: whether it is cancelled is not known")
    if row.get("cancelled") is not True:
        raise _NotCancelled("The booking is not cancelled after the system answered the cancel")


def _same_booking(system, created: dict, appt: dict) -> None:
    """The system's answer to a booking sent again is about it: the patient booked, at the clinic's
    location (review, 2026-12-16: an answer about another was linked as the patient's new booking),
    and, where it says, at the chair, dentist and times sent, and not cancelled (review, 2026-12-16:
    an answer with another chair, cancelled, was linked). Otherwise UnexpectedAnswer: it may have
    booked, so the journal holds it as unknown, and the stuck-operations check finds the booking
    made, by its patient, chair and time, or not."""
    if exact_id(created.get("patient_id")) != appt["patient_id"]:
        raise UnexpectedAnswer("The system answered the booking sent again with another patient's")
    if _elsewhere(system, created):
        raise UnexpectedAnswer("The system answered the booking sent again with another location's")
    for key in ("operatory_id", "provider_id"):
        if created.get(key) is not None and exact_id(created.get(key)) != appt[key]:
            raise UnexpectedAnswer(f"The system answered the booking sent again with another {key}")
    for key in ("start_time", "end_time"):
        if created.get(key) is not None:
            given, sent = _moment(created.get(key)), _moment(appt.get(key))
            if given is None or sent is None or abs(given - sent) > SAME_MOMENT:
                raise UnexpectedAnswer(f"The system answered the booking sent again with another {key}")
    if created.get("cancelled") is True or created.get("deleted") is True:
        raise UnexpectedAnswer("The system answered the booking sent again with it cancelled")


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
