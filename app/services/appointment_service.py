"""Booking a CRM appointment change in the clinic's dental system, through its PracticeSystem.

This service speaks only the core's words (patient, chair, booking window, note); the
clinic's adapter (app.integrations.practice) translates them for its vendor.
"""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app.models.entities import Appointments, Patients, RegisteredClinics, AppointmentSyncLog
from app.schemas.api import AppointmentRequest
from datetime import date, datetime, timezone
from app.infrastructure.cache.operatory_cache import set_operatory_day_appointments_cached, invalidate_operatory_day_cache
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from dataclasses import dataclass 
import logging 
import asyncio
from typing import Literal
from app.domain.appointment_status import BOOKED_IN_CRM, BROKEN, CANCELLED, SCHEDULED
from app.domain.dental_systems import is_installed
from app.domain.errors import CredentialsRejected, IncompleteAnswer, ProviderBusy, RequestRefused, UnexpectedAnswer
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.practice.ports import ChairBooking, NewAppointment, PracticeAppointment, PracticeSystem
from app.domain.operations import OutcomeNeedsPerson, OutcomeNotKnownYet, ReconciliationRequired, RequestNotSent
from app.services.external_operations import ExternalOperations, stored_request
from app.services.reconciliation_checks import (
    HAPPENED, NOT_DONE, WAITING, appointment_to_look_for, created_appointment_finding, look_elsewhere_for_patient,
)
from app.security.encryption import hash_lookup
from uuid import uuid5, NAMESPACE_URL
from app.services.booking_rules import (
    ALREADY_THERE, CHANGED_THERE_LATER, COMPLETED, DATETIME_FORMAT, SEND, Slot, against_the_system, appointment_window,
    chair_is_free, chairs_for, count_move,
)
from app.services.clinic_time import system_time_in_utc

logger = logging.getLogger(__name__)


class CustomerConfigurationSyncError(Exception):
    pass


class ClinicProblem(CustomerConfigurationSyncError):
    """Something only the clinic can fix; sending the event again cannot help until they do.

    code says what kind of problem it is, so alerts are grouped and explained; subject
    narrows it (a calendar, a patient), and events sharing code and subject share one alert.
    The message is shown to clinic staff and emailed, so it must never contain patient details.
    """

    def __init__(self, code: str, message: str, *, subject: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.subject = subject


# ClinicProblem codes. Stored on sync_alerts and shown in notifications, so they name the
# kind of problem, never a vendor: the message says which system it is.
PRACTICE_CREDENTIALS = "practice_credentials"
PRACTICE_UNREACHABLE = "practice_unreachable"   # raised by the worker after an hour of outage
PRACTICE_REFUSED = "practice_refused"
CHAIR_MAPPING = "chair_mapping"
NO_FREE_SLOT = "no_free_slot"
PATIENT_MATCH = "patient_match"
PATIENT_CHANGED = "patient_changed"
SCHEDULE_INCOMPLETE = "schedule_incomplete"
CHANGED_IN_PRACTICE = "changed_in_practice"   # staff changed it there after (or with) the CRM change
VISIT_COMPLETED = "visit_completed"
APPOINTMENT_GONE = "appointment_gone"         # deleted in the dental system


class PracticeSyncError(Exception):
    """The dental system did not answer (timeout, connection): the clinic's line pauses."""


class PracticeNotReached(PracticeSyncError, RequestNotSent):
    """Nothing reached the dental system (no connection): the journal can send it again at once."""


OpenDentalSyncError = PracticeSyncError  # its old name, kept for existing imports


class InternalSyncError(Exception):
    pass


def keys_rejected_message(system: str, *, installed: bool) -> str:
    """What the clinic is told when its dental system refuses FumiSync's keys."""
    if installed:  # no keys of its own: FumiSync's team linked the program on its server
        return (f"{system} does not let FumiSync reach the clinic right now. Contact FumiSync: our team checks the "
                "link to the program on the clinic's server.")
    return f"{system} rejected the clinic's API keys. Update the clinic's {system} keys."


async def call_practice(practice: PracticeSystem, clinic: RegisteredClinics, call, *, operation: str):
    """Await one call to the dental system and turn its failures into the core's outcomes.

    It never touches the session: clinic health is recorded by the worker, once per
    event, so a call to the dental system never decides when other changes are saved."""
    name = practice.name
    log_ctx = {"clinic_id": str(clinic.id), "clinic_name": clinic.clinic_name, "system": name, "operation": operation}
    try:
        result = await call
    except CircuitBreakerOpenError:
        raise
    except ProviderBusy:
        raise  # no outage: the clinic's line waits as long as the system asked (clinic_line)
    except RequestRefused as exc:
        raise ClinicProblem(PRACTICE_REFUSED, getattr(exc, "for_clinic", None) or (
            f"{name} refused the request. Check the clinic's chair mapping and the appointment details in the "
            "CRM.")) from exc
    except CredentialsRejected as exc:
        logger.warning("Dental system rejected the clinic's keys", extra={**log_ctx, "reason": str(exc)})
        raise ClinicProblem(PRACTICE_CREDENTIALS, keys_rejected_message(
            name, installed=is_installed(getattr(practice, "provider", None)))) from exc
    except UnexpectedAnswer as exc:
        # Our team's to look at (the clinic cannot fix it); never read as "nothing there".
        logger.error("Dental system answer could not be read", extra={**log_ctx, "reason": str(exc)})
        raise InternalSyncError(str(exc)) from exc
    except IncompleteAnswer as exc:
        # Never book from part of a chair's day: a taken slot would look free.
        logger.warning("Dental system answer could not be read in full", extra={**log_ctx, "reason": str(exc)})
        raise ClinicProblem(SCHEDULE_INCOMPLETE, f"{exc}, so FumiSync did not book from part of the day. "
                            f"Check that chair's appointments in {name}.") from exc
    except (TimeoutError, ConnectionError) as exc:  # ProviderUnavailable is a ConnectionError
        logger.warning("Dental system connection failure", extra={**log_ctx, "reason": str(exc)})
        if isinstance(exc, RequestNotSent):
            raise PracticeNotReached(f"{name} could not be reached") from exc  # keeps "nothing was sent"
        raise PracticeSyncError(f"{name} is unavailable") from exc
    except Exception as exc:
        logger.exception("Unexpected dental system processing error", extra=log_ctx)
        raise InternalSyncError("Internal processing error") from exc
    logger.info("Dental system operation succeeded", extra=log_ctx)
    return result


BookingAction = Literal["created", "updated", "unchanged", "create", "update", "superseded", "skipped"]

@dataclass
class AppointmentBookingResult:
    apt_num: int | None  # None only when "superseded" or "skipped" reaches a row without the system's number
    action: BookingAction
    # What was written, when it was ("created" or "updated"): the chair, and the start and end on
    # the clinic's wall clock. A system that writes later checks its answer against them
    # (practice_writes).
    chair: int | None = None
    start: datetime | None = None
    end: datetime | None = None
    # An update's appointment as the system showed it just before: what a system that writes later
    # shows again should it not write the update (practice_writes._as_before).
    before: PracticeAppointment | None = None


def _as_utc(value: datetime) -> datetime:
    # SQLite (tests) gives back naive datetimes; PostgreSQL gives aware ones.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def older_than_applied(reserve: Appointments | None, received_at: datetime | None) -> bool:
    """True when a newer event has already been applied to this appointment."""
    if reserve is None or received_at is None or reserve.last_event_received_at is None:
        return False
    return _as_utc(received_at) < _as_utc(reserve.last_event_received_at)


def _note_to_send(reserve: Appointments | None, req: AppointmentRequest) -> str | None:
    """The CRM's note when it differs from the one last written to the dental system, else
    None. It replaces the whole note there. An empty note is never sent, so a workflow that
    leaves the note out cannot wipe the clinic's note."""
    note = (req.Note or "").strip()
    if not note or reserve is None or reserve.note_hash == hash_lookup(note):
        return None
    return note


def _last_sent(reserve: Appointments) -> Slot | None:
    """What we last wrote to the dental system for this appointment, as kept on its row."""
    try:
        return Slot(datetime.strptime(reserve.start_time.strip(), DATETIME_FORMAT),
                    datetime.strptime(reserve.end_time.strip(), DATETIME_FORMAT), reserve.status)
    except ValueError:
        return None


def _shown(start: datetime, end: datetime, status: str) -> str:
    return f"{start:%Y-%m-%d %H:%M} to {end:%H:%M}, {status}"


def record_applied_event(reserve: Appointments, received_at: datetime | None) -> None:
    # The caller commits this with the appointment change itself, so the two never disagree.
    if received_at is not None and not older_than_applied(reserve, received_at):
        reserve.last_event_received_at = received_at

def _keep_break_reason(row: Appointments, req: AppointmentRequest) -> None:
    """Why the appointment broke, as the CRM says ("noshow", "cancelled"), kept on the row (Codex
    review, 2026-12-09). The dental system's change coming back from our own cancellation is then
    no news, and the CRM's no-show is never turned back into a cancellation. Only news is kept:
    the CRM showing what it was shown (a row with no reason reads as cancelled there) leaves the
    row as it is, so a reason the dental system has yet to give is still looked for
    (crm_appointment_service.worth_queueing)."""
    if req.status != BROKEN:
        row.broken_kind = None
    elif row.status != BROKEN or (req.broken_kind or CANCELLED) != (row.broken_kind or CANCELLED):
        row.broken_kind = req.broken_kind


class AppointmentService():
    def __init__(self, db: AsyncSession, clinic: RegisteredClinics, practice: PracticeSystem) : 
        self.practice = practice
        self.db = db
        self.clinic = clinic
        self.operations = ExternalOperations(db)

    def operation_key(self, req, action):
        return f"{action}:{self.clinic.id}:{hash_lookup(req.event_id)}"

    def _utcnow(self) -> datetime:
        return datetime.now(timezone.utc)

    def _apply_status_transition(self, row: Appointments, new_status: str):
        if row.status == new_status:
            return

        row.previous_status = row.status
        row.status = new_status
        row.status_changed_at = self._utcnow()

    async def _call_practice(self, call, *, operation: str):
        return await call_practice(self.practice, self.clinic, call, operation=operation)

    async def chair_day(self, chair: int, day: date) -> list[ChairBooking]:
        """What the chair holds that day, always read fresh from the dental system.

        The copy kept in Redis is for other readers; booking never trusts it, because a
        slot taken a moment ago must count."""
        bookings = await self._call_practice(self.practice.chair_bookings(chair, day), operation="chair_bookings")
        await set_operatory_day_appointments_cached(
            clinic_id=self.clinic.id, operatory=chair, date_start=day.isoformat(), date_end=day.isoformat(),
            appointments=[{"appointment_id": b.appointment_id, "patient_id": b.patient_id,
                           "start": b.start.isoformat(), "end": b.end.isoformat()} for b in bookings])
        return bookings

    async def book(self, req: AppointmentRequest, * , sync_log_service: AppointmentSyncLogService | None = None,
        sync_log: AppointmentSyncLog | None = None, received_at: datetime | None = None) -> AppointmentBookingResult | None:
        """received_at: when our server got this event. Pass it so an older event never
        overwrites a newer one; None skips that check."""
        if self.clinic.is_disabled:
            raise CustomerConfigurationSyncError("Clinic is disabled")
        start_dt, end_dt = self.build_time(req)
        start_text = start_dt.strftime(DATETIME_FORMAT)
        end_text = end_dt.strftime(DATETIME_FORMAT)

        reserve = await self.book_reserve(req, start_text=start_text, end_text=end_text, received_at=received_at)
        if reserve and reserve.pat_id != req.pat_id:
            await self._refuse_if_maybe_booked(reserve)
            reserve.pat_id = req.pat_id  # it never reached the dental system: it simply takes the new patient
            await self.db.commit()
        if older_than_applied(reserve, received_at):
            # The appointment itself is left alone: the dental system already shows a newer state.
            # A comm log or pop-up is not state, so it still goes if this appointment never had one.
            if reserve.AptNum:
                await self.finish_side_effects(reserve, req)
            return AppointmentBookingResult(apt_num=reserve.AptNum, action="superseded")
        adopted = False
        if reserve and not reserve.AptNum:
            await self._settle_earlier_create(req)
            adopted = await self._adopt_confirmed_create(req, reserve)
            if not adopted:
                # Linked, not created: nothing is sent, so it reads as unchanged.
                await self._adopt_staff_booking(req, reserve, start_text=start_text, end_text=end_text)
        existing_aptnum = reserve.AptNum if (reserve and reserve.AptNum ) else None
        note = _note_to_send(reserve, req)

        if reserve and not existing_aptnum and req.status != SCHEDULED and not getattr(
                self.practice, "books_any_status", True):
            # A system that books only appointments that are on (Dentrix and the others, through
            # NexHealth): one the CRM already shows as cancelled, missed or done is not booked there
            # (my default, 2026-12-16). Its row keeps the CRM's state, so a later change that puts it
            # back on books it then.
            self._take_change(reserve, req, start_text=start_text, end_text=end_text)
            record_applied_event(reserve, received_at)
            await self.db.commit()
            return AppointmentBookingResult(apt_num=None, action="skipped")

        if reserve and existing_aptnum:
            change = bool(
            reserve.status != req.status
            or reserve.date != req.date_str
            or reserve.start_time.strip() != start_text
            or reserve.end_time.strip() != end_text
            or reserve.calendar_id != req.calendar_id
            )

            if not change:
                return await self._settle_without_moving(reserve, req, note=note, adopted=adopted, received_at=received_at,
                                                         sync_log_service=sync_log_service, sync_log=sync_log)

        intended_operation: BookingAction = "update" if existing_aptnum else "create"
        if sync_log_service and sync_log:
            await sync_log_service.mark_operation(sync_log, operation=intended_operation)

        chairs = self.mapped_chairs(req)

        if not chairs:
            raise ClinicProblem(CHAIR_MAPPING, f"No chair is mapped to CRM calendar {req.calendar_id} for "
                                f"'{req.status}' appointments. Add it to the clinic's chair mapping.",
                                subject=f"{req.calendar_id}:{req.status}")

        there = None
        if reserve and existing_aptnum:
            # Staff may have changed it there since we last wrote it: read it before writing.
            there = await self._call_practice(self.practice.appointment(int(existing_aptnum)),
                                              operation="read_appointment")
            if there is None:
                # Deleted there. If staff booked the visit again at the CRM's time, that one is it.
                if not await self._adopt_staff_booking(req, reserve, start_text=start_text, end_text=end_text):
                    raise self._gone(reserve, Slot(start_dt, end_dt, req.status))
                return await self._settle_without_moving(reserve, req, note=_note_to_send(reserve, req), adopted=False,
                                                         received_at=received_at, sync_log_service=sync_log_service,
                                                         sync_log=sync_log)
            wanted = Slot(start_dt, end_dt, req.status)
            decision = against_the_system(
                there, wanted=wanted, last_sent=_last_sent(reserve),
                # Another calendar means other chairs; otherwise staff's choice of chair stands.
                chairs=chairs if reserve.calendar_id != req.calendar_id else None,
                crm_changed_at=_as_utc(received_at) if received_at else None,
                there_changed_at=system_time_in_utc(there.changed_at, there.read_at, self.clinic.clinic_timezone,
                                                    now=self._utcnow()))
            if decision == ALREADY_THERE:
                self._take_change(reserve, req, start_text=start_text, end_text=end_text)
                return await self._settle_without_moving(reserve, req, note=note, adopted=adopted, received_at=received_at,
                                                         sync_log_service=sync_log_service, sync_log=sync_log)
            if decision != SEND:
                raise self._left_as_it_is(decision, there, wanted, reserve)
            if there.chair in chairs:
                chairs = [there.chair] + [chair for chair in chairs if chair != there.chair]  # stay in its chair if free

        booking = await self.book_into_chair(req, chairs=chairs, start_dt=start_dt, end_dt=end_dt,
                                             apt_num=existing_aptnum, note=note)

        if booking and there is not None:
            booking.before = there
        if not booking:
            raise ClinicProblem(NO_FREE_SLOT, f"No mapped chair is free on {req.date_str} from {req.start_str} "
                                f"to {req.end_str}. Free a chair in {self.practice.name} or move the appointment in the CRM.")
        
        logger.info(f"Appointment is being booked for {booking.apt_num} in {chairs} for clinic {self.clinic.clinic_name}")
        if reserve:
            reserve.AptNum = booking.apt_num
            self._take_change(reserve, req, start_text=start_text, end_text=end_text)
            record_applied_event(reserve, received_at)
            sent_note = (req.Note or "").strip() if booking.action == "created" else note
            if sent_note:
                reserve.note_hash = hash_lookup(sent_note)
            if booking.action == "created":
                await self.operations.mark_applied(self.operation_key(req, "appointment_create"))
            await self.db.commit()

        if reserve:
            await self.finish_side_effects(reserve, req)
        return booking

    def _take_change(self, reserve: Appointments, req: AppointmentRequest, *, start_text: str, end_text: str) -> None:
        """Record on the row that the dental system now holds the CRM change: from here on it is
        what we last wrote there."""
        _keep_break_reason(reserve, req)
        self._apply_status_transition(reserve, req.status)
        count_move(reserve, start_text)
        reserve.date = req.date_str
        reserve.start_time = start_text
        reserve.end_time = end_text
        reserve.calendar_id = req.calendar_id

    async def _settle_without_moving(self, reserve: Appointments, req: AppointmentRequest, *, note: str | None,
                                     adopted: bool, received_at: datetime | None,
                                     sync_log_service: AppointmentSyncLogService | None,
                                     sync_log: AppointmentSyncLog | None) -> AppointmentBookingResult:
        """The dental system already shows the appointment as the CRM has it: nothing to move."""
        _keep_break_reason(reserve, req)  # a no-show marked in the CRM changes nothing in the dental system
        if note is not None:
            # Only the note differs. Send just the note: no chair check, so a note change is
            # never refused because the chair has since filled up.
            await self._call_practice(self.practice.replace_note(reserve.AptNum, note), operation="replace_note")
            reserve.note_hash = hash_lookup(note)
        if sync_log_service and sync_log:
            await sync_log_service.mark_operation(sync_log, operation="unchanged" if note is None else "update")
        record_applied_event(reserve, received_at)
        await self.db.commit()
        await self.finish_side_effects(reserve, req)
        return AppointmentBookingResult(apt_num=int(reserve.AptNum),
                                        action="created" if adopted else ("unchanged" if note is None else "updated"))

    def _left_as_it_is(self, decision: str, there, wanted: Slot, reserve: Appointments) -> ClinicProblem:
        """Why a CRM change was not sent to an appointment staff changed there. The two systems now
        disagree; a person brings them back together, and a retry finishes once they do."""
        name = self.practice.name
        shows, asks = _shown(there.start, there.end, there.status), _shown(wanted.start, wanted.end, wanted.status)
        subject = f"appointment:{hash_lookup(reserve.event_id)}"
        if decision == COMPLETED:
            return ClinicProblem(VISIT_COMPLETED, f"{name} shows this visit as complete ({shows}), and FumiSync never "
                                 f"changes a completed visit, so the CRM change ({asks}) was not sent. If the patient "
                                 f"needs another visit, book a new appointment in the CRM.", subject=subject)
        when = ("after the CRM change reached FumiSync" if decision == CHANGED_THERE_LATER
                else "at about the same time as the CRM change, so FumiSync cannot tell which is newer")
        return ClinicProblem(CHANGED_IN_PRACTICE, f"Staff changed this appointment in {name} {when}. FumiSync left "
                             f"{name} as it is: it shows {shows}, while the CRM asks for {asks}. Change the CRM to "
                             f"match {name}, or {name} to match the CRM; FumiSync finishes once they agree.",
                             subject=subject)

    def _gone(self, reserve: Appointments, wanted: Slot) -> ClinicProblem:
        name = self.practice.name
        return ClinicProblem(APPOINTMENT_GONE, f"The appointment FumiSync booked in {name} for "
                             f"{reserve.start_time[:16]} is no longer there: it was deleted in {name}. FumiSync does not "
                             f"book it again on its own. If the visit is still on, book it in {name} at the time the "
                             f"CRM shows ({_shown(wanted.start, wanted.end, wanted.status)}); FumiSync links to it "
                             f"on its next try.", subject=f"appointment:{hash_lookup(reserve.event_id)}")

    async def _adopt_staff_booking(self, req: AppointmentRequest, reserve: Appointments, *, start_text: str,
                                   end_text: str) -> bool:
        """Link the appointment to one staff already booked there for this patient, at the CRM's
        time and status, rather than book the patient twice. Staff book by hand what the CRM also
        has, and once the dental system's bookings are copied to the CRM, the CRM sends them back.

        Not one already linked to another CRM appointment. Its note is staff's and is kept."""
        start_dt, end_dt = datetime.strptime(start_text, DATETIME_FORMAT), datetime.strptime(end_text, DATETIME_FORMAT)
        bookings = await self._call_practice(self.practice.patient_bookings(req.pat_Num),
                                             operation="check_patient_bookings")
        subject = f"appointment:{hash_lookup(req.event_id)}"
        if bookings is None:
            raise ClinicProblem(SCHEDULE_INCOMPLETE, f"{self.practice.name} has more appointments for this patient than "
                                "FumiSync can read, so it did not book: it could not check whether staff already booked "
                                f"this one. Check the patient's appointments in {self.practice.name}.", subject=subject)
        same = [b.appointment_id for b in bookings
                if (b.start, b.end, b.status) == (start_dt, end_dt, req.status)]
        if not same:
            return False
        linked = set(await self.db.scalars(select(Appointments.AptNum).where(
            Appointments.clinic_id == self.clinic.id, Appointments.AptNum.in_(same),
            Appointments.event_id != req.event_id)))
        free = sorted(set(same) - linked)
        if not free:
            return False
        if len(free) > 1:
            raise ClinicProblem(CHANGED_IN_PRACTICE, f"{self.practice.name} already has {len(free)} appointments for this "
                                f"patient at {_shown(start_dt, end_dt, req.status)}, so FumiSync cannot tell which one "
                                f"the CRM appointment is. Cancel the extra ones in {self.practice.name}.", subject=subject)
        reserve.AptNum = free[0]
        self._take_change(reserve, req, start_text=start_text, end_text=end_text)
        note = (req.Note or "").strip()
        if note:
            reserve.note_hash = hash_lookup(note)  # staff's own note there is kept
        await self.db.commit()
        return True

    async def _settle_earlier_create(self, req: AppointmentRequest) -> None:
        """If an earlier attempt to create this appointment timed out, ask the dental system's
        own records what it did before doing anything else: creating again could double-book.

        Found: recorded as created, and the caller reuses its number. Missing after
        OPENDENTAL_NOT_DONE_AFTER: recorded as not done, so it is created afresh. Otherwise
        raises OutcomeNotKnownYet (look again shortly) or OutcomeNeedsPerson.
        """
        operation = await self.operations.get(self.operation_key(req, "appointment_create"))
        if not self.operations.unknown(operation):
            return
        request = stored_request(operation)
        lookup = appointment_to_look_for(request)
        if lookup is None:
            raise OutcomeNeedsPerson("An earlier booking attempt timed out before its details were kept")
        chair, day = lookup
        bookings = await self._call_practice(self.practice.chair_bookings(chair, day),
                                             operation="check_earlier_booking")
        age = self._utcnow() - _as_utc(operation.created_at)
        finding = created_appointment_finding(bookings, request, age)
        if finding.outcome == NOT_DONE:
            # Not in its slot: staff may have moved it. Only "nowhere else" means not made.
            finding = await look_elsewhere_for_patient(
                self.db, self.clinic, finding, request, sent_at=operation.created_at,
                read_patient_bookings=lambda patient: self._call_practice(
                    self.practice.patient_bookings(patient), operation="check_patient_bookings"))
        if finding.outcome == HAPPENED:
            await self.operations.settle_from_provider_read(
                operation, result={"AptNum": int(finding.fields["AptNum"])}, evidence=finding.evidence)
        elif finding.outcome == NOT_DONE:
            await self.operations.settle_from_provider_read(operation, result=None, evidence=finding.evidence)
        elif finding.outcome == WAITING:
            raise OutcomeNotKnownYet(f"An earlier booking attempt timed out. {finding.evidence}")
        else:
            raise OutcomeNeedsPerson(finding.evidence)

    async def _adopt_confirmed_create(self, req: AppointmentRequest, reserve: Appointments) -> bool:
        # An earlier attempt created this appointment in the dental system, and the journal
        # knows its number (from the system's answer, a person, or the automatic check), but the
        # row never got it. Without this the next attempt books again: our own appointment
        # now fills the slot, so it picks another chair and the journal refuses the request.
        key = self.operation_key(req, "appointment_create")
        result = await self.operations.confirmed_result(key)
        if not result or not result.get("AptNum"):
            return False
        reserve.AptNum = int(result["AptNum"])
        await self.operations.mark_applied(key)
        await self.db.commit()
        return True

    async def finish_side_effects(self, reserve: Appointments, req: AppointmentRequest) -> None:
        if reserve and not reserve.commslog_done and req.commslog:   # type: ignore
            if await self._side_effect_sent(self.handle_commslog, req, "commslog"):
                reserve.commslog_done = True
                await self.operations.mark_applied(self.operation_key(req, "commslog"))
                await self.db.commit()

        if  reserve and not reserve.popups_done and req.pop_up:   # type: ignore
            if await self._side_effect_sent(self.handle_popups, req, "popup"):
                reserve.popups_done = True
                await self.operations.mark_applied(self.operation_key(req, "popup"))
                await self.db.commit()

    async def _side_effect_sent(self, send, req: AppointmentRequest, action: str) -> bool:
        """True once the dental system has the appointment's comm log (or pop-up): sent now, or
        by an earlier attempt. One per appointment, under one journal key, which keeps the text
        it was first sent with. So the journal is read first: a newer event's text (perhaps
        different) is never sent once an earlier one went or may have gone; sending it would be
        refused by the journal (OperationRequestMismatch) and fail the event, again and again."""
        operation = await self.operations.get(self.operation_key(req, action))
        if operation is not None and operation.state in ("succeeded", "applied"):
            # Sent and confirmed, but saving that here failed: take it as sent.
            return True
        try:
            if self.operations.unknown(operation):
                raise ReconciliationRequired("An earlier attempt has an unknown outcome")
            await send(req)
            return True
        except ReconciliationRequired:
            # An earlier attempt to add this note timed out; adding it again could duplicate
            # it. It is listed in tools.stuck_operations for a person. The appointment itself
            # is already right, so the event carries on rather than waiting on a note.
            logger.warning("Skipped a %s whose earlier attempt has an unknown outcome", action,
                           extra={"clinic_id": str(self.clinic.id)})
            return False


    async def book_into_chair(self, req: AppointmentRequest, *, chairs: list[int], start_dt: datetime,
                              end_dt: datetime, apt_num: int | None, note: str | None = None
                              ) -> AppointmentBookingResult | None:
        """Book (or move) the appointment into the first mapped chair that is free then."""
        day = start_dt.date()
        days = await asyncio.gather(*[self.chair_day(chair, day) for chair in chairs])
        for chair, bookings in zip(chairs, days):
            if not chair_is_free(bookings, start_dt, end_dt, ignore_appointment_id=apt_num):
                continue
            if apt_num:
                logger.info(f"Moving appointment {apt_num} to chair {chair}")
                await self.update_appointment(req, apt_num=apt_num, chair=chair, start_dt=start_dt, end_dt=end_dt,
                                              note=note)
                await self._forget_chair_day(chair, day)
                return AppointmentBookingResult(apt_num=int(apt_num), action="updated", chair=chair, start=start_dt,
                                                end=end_dt)

            logger.info(f"Creating appointment in chair {chair}")
            created = await self.create_appointment(req, chair=chair, start_dt=start_dt, end_dt=end_dt)
            created_aptnum = created.get("AptNum")
            if created_aptnum is None:
                return None
            await self._forget_chair_day(chair, day)
            return AppointmentBookingResult(apt_num=int(created_aptnum), action="created", chair=chair, start=start_dt,
                                            end=end_dt)
        return None

    async def _forget_chair_day(self, chair: int, day: date) -> None:
        await invalidate_operatory_day_cache(clinic_id=self.clinic.id, operatory=chair,
                                             date_start=day.isoformat(), date_end=day.isoformat())

    async def refuse_patient_change(self, appointment_ref: str, contact_ref: str) -> None:
        """Refuse a CRM change that puts another contact on an appointment that may already be
        in the dental system. Call it before the contact is matched to a patient, which can add
        a patient there: a refused change then looks up and sends nothing at all.

        An appointment keeps the patient it was booked for. Reusing it for another contact would
        leave it silently theirs, or send the new contact's details (a note) to it, and there is
        no checked way to move an appointment between patients."""
        if not appointment_ref or not contact_ref:
            return  # matching the patient refuses these with its own reason
        row = await self.db.scalar(select(Appointments).filter_by(clinic_id=self.clinic.id, event_id=appointment_ref)
                                   .limit(1))
        if row is None:
            return
        booked_for = await self.db.scalar(select(Patients.contact_id_hash).where(Patients.id == row.pat_id))
        if booked_for != hash_lookup(contact_ref):
            await self._refuse_if_maybe_booked(row)

    async def _refuse_if_maybe_booked(self, row: Appointments) -> None:
        """Raises ClinicProblem(PATIENT_CHANGED) if this appointment may be in the dental system:
        it has its number there, or the journal still holds an attempt to create it (an attempt
        known not to have happened is retired from its key, so it no longer counts)."""
        if row.AptNum is None:
            if await self.operations.get(self.operation_key(row, "appointment_create")) is None:
                return
        name = self.practice.name
        raise ClinicProblem(
            PATIENT_CHANGED,
            f"The CRM appointment booked in {name} for {row.start_time[:16]} now has a different contact from "
            f"the patient it was booked for, and FumiSync never moves an appointment from one patient to another. Put the "
            f"original contact back on the appointment in the CRM, or book a new appointment for the right "
            f"contact and cancel the old one in {name}.",
            subject=f"appointment:{hash_lookup(row.event_id)}")

    async def book_reserve(self, req: AppointmentRequest, start_text: str, end_text: str, *,
                           received_at: datetime | None = None) -> Appointments | None:
        """The CRM appointment's row, made when it first arrives: booked in the CRM (marketing),
        when the booking reached us (received_at; now when not given)."""
        if  not req.event_id:
            return None 

        row = await self.db.scalar(select(Appointments).filter_by(clinic_id = self.clinic.id , event_id = req.event_id).limit(1))
        if row:
            return row 
        
        row = Appointments(
        clinic_id=self.clinic.id,
        event_id=req.event_id,
        status=req.status,
        previous_status=None,
        status_changed_at=self._utcnow(),
        start_time=start_text,
        end_time=end_text,
        date=req.date_str,
        calendar_id=req.calendar_id,
        pat_id=req.pat_id,          
        AptNum=None,               
        broken_kind=req.broken_kind if req.status == BROKEN else None,
        booked_by=BOOKED_IN_CRM,
        booked_at=_as_utc(received_at) if received_at else self._utcnow(),
        times_moved=0,
        # FumiSync added the patient to the dental system for this booking: a first visit. Otherwise
        # the dental system says, once it sends the appointment back (crm_appointment_service).
        new_patient=True if req.new_patient else None,
         )
        
        try:
            self.db.add(row)
            await self.db.commit()
            await self.db.refresh(row)
            return row 
        
        except IntegrityError:
            await self.db.rollback()
            return (
            await self.db.scalar(select(Appointments)
            .filter_by(clinic_id=self.clinic.id, event_id=req.event_id).limit(1))
        )

        except SQLAlchemyError:
        # Anything else is a real DB issue — stop
            await self.db.rollback()
            raise

    async def create_appointment(self, req: AppointmentRequest, *, chair: int, start_dt: datetime,
                                 end_dt: datetime) -> dict:
        """Create it through the journal, so a create that times out is never repeated blindly.
        The journal keeps the request in the core's words and the system's id as "AptNum"."""
        appointment = NewAppointment(patient_id=req.pat_Num, chair=chair, start=start_dt, end=end_dt,
                                     status=req.status, note=req.Note)
        request = {"patient_id": req.pat_Num, "chair": chair, "start": start_dt.strftime(DATETIME_FORMAT),
                   "end": end_dt.strftime(DATETIME_FORMAT), "status": req.status, "note": req.Note}

        async def create():
            apt_num = await self._call_practice(self.practice.create_appointment(appointment),
                                                operation="create_appointment")
            return {"AptNum": int(apt_num)}
        return await self.operations.execute(key=self.operation_key(req, "appointment_create"),
            resource_id=uuid5(NAMESPACE_URL, f"{self.clinic.id}:{req.event_id}"), action="appointment_create",
            request=request, call=create)

    async def update_appointment(self, req: AppointmentRequest, *, apt_num: int, chair: int, start_dt: datetime,
                                 end_dt: datetime, note: str | None = None) -> None:
        # A move sets fixed values, so sending it twice does no harm: no journal needed.
        await self._call_practice(self.practice.move_appointment(apt_num, chair=chair, start=start_dt, end=end_dt,
                                                                 status=req.status, note=note),
                                  operation="move_appointment")

    async def handle_commslog(self, req : AppointmentRequest):
        if not req.commslog:
            return 

        async def create():
            await self._call_practice(self.practice.add_comm_log(req.pat_Num, req.commslog), operation="add_comm_log")
            return {"created": True}
        await self.operations.execute(key=self.operation_key(req, "commslog"),
            resource_id=uuid5(NAMESPACE_URL, f"{self.clinic.id}:{req.event_id}"), action="commslog",
            request={"patient_id": req.pat_Num, "text": req.commslog}, call=create)

    async def handle_popups(self, req: AppointmentRequest):
        if not req.pop_up:
            return 

        async def create():
            await self._call_practice(self.practice.add_popup(req.pat_Num, req.pop_up), operation="add_popup")
            return {"created": True}
        await self.operations.execute(key=self.operation_key(req, "popup"),
            resource_id=uuid5(NAMESPACE_URL, f"{self.clinic.id}:{req.event_id}"), action="popup",
            request={"patient_id": req.pat_Num, "text": req.pop_up}, call=create)

    def mapped_chairs(self, req: AppointmentRequest) -> list[int]:
        return chairs_for(self.clinic, req.status, req.calendar_id)

    def build_time(self, req: AppointmentRequest) -> tuple[datetime, datetime]:
        return appointment_window(req.date_str, req.start_str, req.end_str, req.clinic_timezone)
