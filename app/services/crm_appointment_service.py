"""Copy the dental system's appointment changes to the clinic's CRM (OpenDental -> GoHighLevel).

The appointments table is the logbook (owner, 2026-12-07): one row per appointment, holding both
ids (event_id: the CRM's, AptNum: the dental system's) and what the two systems last agreed on.

- An appointment we already sync is found by its AptNum, with no patient search. If nothing the
  CRM shows changed (a chair move within one calendar, a note, our own change coming back),
  nothing is sent. Otherwise the CRM's appointment is read first (against_the_crm), then updated
  by its id.
- A new appointment is synced whatever its status, Scheduled, Complete or Broken (owner,
  2026-12-08: every visit on the schedule, so the CRM shows what the dental system shows), when
  its chair is in the clinic's chair map (owner, 2026-12-07). Only what is not a visit stays out
  (planned treatment, a patient note), and a broken visit already taken off the schedule (no
  chair, no time). The patient's contact is found or added (contact_creation), then the
  appointment is booked in its own status, with the CRM's automations on (owner, 2026-12-08).
- An appointment deleted in the dental system is cancelled in the CRM, never deleted there.
- A booking is made through the operation journal (external_operations), as the dental-system
  direction's are: what is sent is written down first. If the CRM's answer is lost, the next try
  looks for that booking as it was sent (contact, calendar, time), never as the appointment is
  now, since it may have been moved or completed meanwhile. Found: it is linked, then brought up
  to what the dental system shows. Not found: it is only taken as not made once CRM_NOT_DONE_AFTER
  has passed, because a CRM may list a new appointment late; until then the change waits. Nor is
  missing from where it was sent proof that it was never made (Codex review, 2026-12-08): staff
  may have moved it in the CRM before it was looked for. So the contact's other appointments are
  read too, and any added since it was sent that FumiSync did not book itself could be it: a
  person settles it (tools.stuck_operations). So a lost answer never makes a second appointment.

The CRM not answering is not the dental system not answering: CrmUnavailable makes the change
wait and go later, without using its retries or pausing the clinic's other changes.
"""
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import exists, select

from app.domain.appointment_status import BOOKED_IN_PRACTICE, BROKEN
from app.domain.errors import CredentialsRejected, RequestRefused
from app.domain.operations import OutcomeNeedsPerson, OutcomeNotKnownYet
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.crm.ports import CrmAccount, CrmBooking
from app.integrations.practice.ports import PracticeChange, PracticeSystem
from app.models.entities import Appointments, InboundEvent, Patients, RegisteredClinics
from app.security.encryption import hash_lookup
from app.services.appointment_service import (
    CHAIR_MAPPING, PATIENT_CHANGED, ClinicProblem, call_practice, older_than_applied, record_applied_event,
)
from app.services.booking_rules import (
    ALREADY_THERE, CHANGED_THERE_LATER, DATETIME_FORMAT, CrmSlot, against_the_crm, count_move, crm_calendar_for,
    new_appointment_calendars,
)
from app.services.clinic_time import clinic_moment, zone
from app.services.contact_creation import CRM_NOT_DONE_AFTER, ContactService
from app.services.external_operations import ExternalOperations, stored_request

logger = logging.getLogger(__name__)

# ClinicProblem codes (shown in alerts; they name the kind of problem, never a vendor).
CRM_CREDENTIALS = "crm_credentials"
CRM_REFUSED = "crm_refused"
CHANGED_IN_CRM = "changed_in_crm"              # the CRM was changed after the dental system's change
CRM_APPOINTMENT_GONE = "crm_appointment_gone"  # deleted in the CRM
CRM_DUPLICATES = "crm_duplicates"              # the contact has several CRM appointments at that time

# An event's statuses once it is closed (clinic_line.DONE; not imported: clinic_line imports this module).
_CLOSED = ("processed", "superseded", "retired")

CRM_CREATE = "crm_appointment_create"  # the journal's action for a booking made in the CRM
# A booking whose answer was lost and that the CRM does not list is only taken as not made once
# CRM_NOT_DONE_AFTER (contact_creation) has passed since it was sent: a CRM may list a new
# appointment late. Until then the change waits and looks again every couple of minutes
# (OutcomeNotKnownYet), without using a retry. Then the contact's appointments added since it was
# sent are looked at, from this much earlier: the CRM's clock and ours may differ a little, and
# erring early only means a person checks.
CRM_ADDED_MARGIN = timedelta(minutes=5)
# A Broken appointment the dental system gave no reason for is asked again, at each of its changes,
# this long after it broke (Codex review, 2026-12-09): staff may chart the missed-appointment code
# afterwards. Then it reads as cancelled in the CRM for good, and its changes are filtered as usual.
BREAK_REASON_FOR = timedelta(days=7)


class CrmUnavailable(Exception):
    """The CRM did not answer (timeout, connection, its breaker open): the change waits and goes later."""


@dataclass
class CrmSyncResult:
    action: str  # "created", "updated", "unchanged", "superseded" or "skipped" (not an appointment we sync)
    reason: str
    appointment_id: UUID | None = None
    pat_id: UUID | None = None


class CrmAppointmentService:
    def __init__(self, db, clinic: RegisteredClinics, practice: PracticeSystem, crm: CrmAccount, *, crm_name: str,
                 notify: bool = True, first_load: bool = False):
        """notify: let the CRM's automations run for what is booked or changed (owner: live changes
        do; the first load does not). first_load: one of the clinic's first-load appointments
        (services.first_load): before booking it, look for the booking the CRM already has."""
        self.db = db
        self.clinic = clinic
        self.practice = practice
        self.crm = crm
        self.crm_name = crm_name
        self.notify = notify
        self.first_load = first_load
        self.operations = ExternalOperations(db)

    # ------------------------------------------------------------ applying

    async def apply(self, change: PracticeChange, *, received_at: datetime | None) -> CrmSyncResult:
        """Take one dental-system change to the CRM. received_at: when it reached us."""
        change = seen_by(self.clinic, change)
        row = await linked_row(self.db, self.clinic, change.appointment_id)
        if row is None:
            # A booking an earlier try made, whose answer was lost: linked first, then this change
            # goes to it like to any appointment we sync (even one deleted or moved off the map since).
            row = await self._link_earlier_booking(change.appointment_id)
        if row is None:
            reason = not_synced(self.clinic, change, system=self.practice.name, crm=self.crm_name)
            if reason is not None:
                return CrmSyncResult("skipped", reason)
            return await self._create(change, received_at)
        if older_than_applied(row, received_at):
            return CrmSyncResult("superseded", "A newer change to this appointment was already synced",
                                 row.id, row.pat_id)
        learn_visit(row, change, self._entered(change))
        if change.deleted or change.status is None:
            # Gone, or no longer a visit (made Planned, a patient note: Codex review #5, 2026-12-09):
            # either way it left the schedule, so it is cancelled in the CRM, never left booked.
            stored = _stored(row)
            if row.status == BROKEN or stored is None:
                return CrmSyncResult("unchanged", f"Already cancelled in {self.crm_name}", row.id, row.pat_id)
            wanted = CrmSlot(row.calendar_id, stored.start, stored.end, BROKEN)
            return await self._send(row, wanted, broken_kind=None, received_at=received_at)
        if await booked_for_another_patient(self.db, row, change):
            # As the CRM's own changes (appointment_service.refuse_patient_change): never moved from
            # one patient to another, so the booking of the person it was made for is left alone.
            raise ClinicProblem(PATIENT_CHANGED, f"{self.practice.name} now shows the appointment "
                                f"{_shown(_stored(row))} under a different patient from the one it was booked for "
                                f"in {self.crm_name} (two patient records merged in {self.practice.name} do this), "
                                f"so FumiSync did not change it in {self.crm_name}: it never moves an appointment "
                                f"from one patient to another. Check who the visit is for, and set the appointment "
                                f"right in {self.crm_name} by hand.", subject=f"appointment:{hash_lookup(row.event_id)}")
        asking_again = reason_not_given_yet(row, change)
        broken_kind = await self._broken_kind(row, change) if change.status == BROKEN else None
        wanted = wanted_slot(self.clinic, row, change, broken_kind=broken_kind)
        if asking_again and wanted is not None and wanted == _stored(row):
            # Let in only to ask why it broke, and the CRM already shows it right: no reason yet, or
            # "cancelled", as shown. Not a sync, so not billed; a reason given is kept, not asked again.
            row.broken_kind = broken_kind
            record_applied_event(row, received_at)
            await self.db.commit()
            said = (f"{self.practice.name} has not said why it broke yet" if broken_kind is None
                    else f"{self.practice.name} says it was cancelled")
            return CrmSyncResult("skipped", f"{said}; {self.crm_name} already shows it cancelled", row.id, row.pat_id)
        if wanted is None:
            raise ClinicProblem(CHAIR_MAPPING, f"The clinic's chair map does not say which {self.crm_name} calendar "
                                f"a {change.status} appointment in chair {change.chair} belongs on, so the appointment "
                                f"{_shown(_stored(row))} was not changed in {self.crm_name}. List one calendar for "
                                f"'{change.status}' appointments in the chair map.",
                                subject=f"{change.status}:{change.chair}")
        return await self._send(row, wanted, broken_kind=broken_kind, received_at=received_at)

    async def _send(self, row: Appointments, wanted: CrmSlot, *, broken_kind: str | None,
                    received_at: datetime | None) -> CrmSyncResult:
        stored = _stored(row)
        if wanted == stored:
            record_applied_event(row, received_at)
            await self.db.commit()
            return CrmSyncResult("unchanged", f"{self.crm_name} already shows it", row.id, row.pat_id)
        there = await self._call_crm(self.crm.appointment(row.event_id), operation="read_appointment")
        subject = f"appointment:{hash_lookup(row.event_id)}"
        if there is None or there.deleted:
            raise ClinicProblem(CRM_APPOINTMENT_GONE, f"The appointment {_shown(stored)} was deleted in "
                                f"{self.crm_name}, so FumiSync did not copy {self.practice.name}'s change to it. Book "
                                f"it again in {self.crm_name} if the visit still stands.", subject=subject)
        shown_there = CrmSlot(there.calendar_ref, self._wall(there.start), self._wall(there.end), there.status,
                              there.broken_kind)
        decision = against_the_crm(shown_there, wanted=wanted, last_seen=stored, crm_changed_at=there.changed_at,
                                   change_arrived_at=_as_utc(received_at) if received_at else None)
        if decision == CHANGED_THERE_LATER:
            raise ClinicProblem(CHANGED_IN_CRM, f"{self.crm_name} shows {_shown(shown_there)} for the appointment "
                                f"{self.practice.name} shows as {_shown(wanted)}, and {self.crm_name}'s change was "
                                f"made after {self.practice.name}'s, so FumiSync left both as they are. "
                                f"{self.crm_name}'s change goes to {self.practice.name} when its workflow sends it; if "
                                "it does not, set the appointment the same in both.", subject=subject)
        if decision != ALREADY_THERE:
            await self._call_crm(self.crm.update_appointment(row.event_id, self._booking(wanted, broken_kind),
                                                             notify=self.notify), operation="update_appointment")
        _take(row, wanted, broken_kind=broken_kind)
        record_applied_event(row, received_at)
        await self.db.commit()
        if decision == ALREADY_THERE:
            return CrmSyncResult("unchanged", f"{self.crm_name} already shows it", row.id, row.pat_id)
        return CrmSyncResult("updated", f"Updated in {self.crm_name} successfully", row.id, row.pat_id)

    async def _create(self, change: PracticeChange, received_at: datetime | None) -> CrmSyncResult:
        """Book it in the CRM in its own status: Scheduled, Complete or Broken (not_synced said it goes in)."""
        calendars = new_appointment_calendars(self.clinic, change.status, change.chair)
        wanted = CrmSlot(calendars[0], change.start, change.end, change.status)
        if len(calendars) > 1:
            raise ClinicProblem(CHAIR_MAPPING, f"The chair map puts chair {change.chair} under {len(calendars)} "
                                f"{self.crm_name} calendars, so FumiSync cannot tell which one the appointment "
                                f"{_shown(wanted)} belongs on. Keep each chair under one calendar per status in "
                                "the chair map.", subject=f"{change.status}:{change.chair}")
        await self._wait_for_our_own_booking(change)
        broken_kind = await self._broken_kind(None, change) if change.status == BROKEN else None
        wanted = CrmSlot(wanted.calendar_ref, wanted.start, wanted.end, wanted.status, broken_kind)
        contacts = ContactService(self.db, self.clinic, self.practice, self.crm, crm_name=self.crm_name,
                                  call_crm=self._call_crm)
        pat_id, contact_ref = await contacts.resolve_contact(change.patient_id, appointment=_shown(wanted))
        if self.first_load:
            found = await self._booked_there_already(contact_ref, wanted)
            if found is not None:
                return await self._link_found(change, found, pat_id=pat_id, wanted=wanted, received_at=received_at)
        booking = self._booking(wanted, wanted.broken_kind)
        key = self._create_key(change.appointment_id)

        async def create() -> dict:
            return {"appointment_ref": await self.crm.create_appointment(contact_ref, booking, notify=self.notify)}
        result = await self._call_crm(self.operations.execute(
            key=key, resource_id=uuid5(NAMESPACE_URL, f"{self.clinic.id}:practice:{change.appointment_id}"),
            action=CRM_CREATE, request={"contact_ref": contact_ref, "pat_id": str(pat_id), **_as_request(wanted)},
            call=create), operation="create_appointment")
        # Only the dental system had it: the front desk booked it, also before FumiSync (the first load).
        entered = self._entered(change)
        row = _new_row(self.clinic, change.appointment_id, pat_id=pat_id, event_ref=result["appointment_ref"],
                       slot=wanted, received_at=received_at, broken_kind=broken_kind, booked_by=BOOKED_IN_PRACTICE,
                       booked_at=entered or (None if self.first_load else datetime.now(timezone.utc)),
                       new_patient=change.new_patient)
        await self.operations.mark_applied(key)  # saved with the row: neither without the other
        self.db.add(row)
        await self.db.commit()
        return CrmSyncResult("created", f"Created in {self.crm_name} successfully", row.id, pat_id)

    async def _booked_there_already(self, contact_ref: str, wanted: CrmSlot):
        """The CRM appointment the patient already has at this time, not linked to another
        appointment (owner, 2026-12-08: the first load matches before it books). Before FumiSync,
        staff often typed the same visit in both systems. None: the CRM has none, so it is booked.
        Several: the one on the calendar the appointment belongs on, then the one in its status;
        still several, a person settles it, since linking the wrong one would move another visit."""
        shown = await self._call_crm(self.crm.contact_appointments(contact_ref), operation="contact_appointments")
        same_time = [a for a in shown if not a.deleted and self._wall(a.start) == wanted.start]
        if not same_time:
            return None
        linked = set(await self.db.scalars(select(Appointments.event_id).where(
            Appointments.clinic_id == self.clinic.id, Appointments.event_id.in_([a.appointment_ref for a in same_time]))))
        free = [a for a in same_time if a.appointment_ref not in linked]
        for narrower in (lambda a: a.calendar_ref == wanted.calendar_ref, lambda a: a.status == wanted.status):
            if len(free) > 1:
                free = [a for a in free if narrower(a)] or free
        if len(free) > 1:
            raise ClinicProblem(CRM_DUPLICATES, f"The patient of the appointment {_shown(wanted)} has {len(free)} "
                                f"{self.crm_name} appointments at that time, so FumiSync cannot tell which one is "
                                f"{self.practice.name}'s and did not add another. Delete the extra ones in "
                                f"{self.crm_name}.", subject=f"appointment:{hash_lookup(free[0].appointment_ref)}")
        return free[0] if free else None

    async def _link_found(self, change: PracticeChange, found, *, pat_id: UUID, wanted: CrmSlot,
                          received_at: datetime | None) -> CrmSyncResult:
        """Link the dental system's appointment to the booking the CRM already had, as the CRM shows
        it, then bring that booking to what the dental system shows (its calendar, end, status)."""
        shown = CrmSlot(found.calendar_ref, self._wall(found.start), self._wall(found.end), found.status,
                        found.broken_kind)
        # Both systems had it before FumiSync: who booked it is not known.
        row = _new_row(self.clinic, change.appointment_id, pat_id=pat_id, event_ref=found.appointment_ref, slot=shown,
                       received_at=None, broken_kind=found.broken_kind, booked_by=None,
                       booked_at=self._entered(change), new_patient=change.new_patient)
        self.db.add(row)
        await self.db.commit()
        result = await self._send(row, wanted, broken_kind=wanted.broken_kind, received_at=received_at)
        return replace(result, reason=f"Already in {self.crm_name}: linked. {result.reason}")

    def _entered(self, change: PracticeChange) -> datetime | None:
        """When the dental system says the appointment was entered, as a moment; None when it does
        not say, or says it on a clock FumiSync cannot read. Never later than now (its clock is off)."""
        if change.entered_at is None:
            return None
        try:
            entered = clinic_moment(change.entered_at, self.clinic.clinic_timezone).astimezone(timezone.utc)
        except ValueError:
            return None
        return min(entered, datetime.now(timezone.utc))

    def _create_key(self, appointment_id: int) -> str:
        return f"{CRM_CREATE}:{self.clinic.id}:{appointment_id}"

    async def _link_earlier_booking(self, appointment_id: int) -> Appointments | None:
        """The row for a booking an earlier try made in the CRM but never linked (its answer was
        lost, or the worker stopped before saving it); None when no earlier try made one.

        The row holds what that try sent, so the change being applied is compared with what the
        CRM really shows. Raises OutcomeNotKnownYet while it cannot be told yet."""
        key = self._create_key(appointment_id)
        operation = await self.operations.get(key)
        if operation is None or operation.state == "failed":
            return None  # never tried, or checked and not made
        request = stored_request(operation)
        if request is None:
            raise OutcomeNeedsPerson(f"An earlier booking in {self.crm_name} was made, but what it sent was not kept")
        sent = _sent_slot(request)
        if self.operations.unknown(operation):
            event_ref = await self._find_earlier_booking(operation, request, sent)
            if event_ref is None:
                return None
        else:
            event_ref = (await self.operations.confirmed_result(key) or {}).get("appointment_ref")
            if not event_ref:
                raise OutcomeNeedsPerson(f"An earlier booking in {self.crm_name} has no appointment id on record")
        # The earlier try was _create's: booked at the front desk. When is learnt from the change.
        row = _new_row(self.clinic, appointment_id, pat_id=UUID(request["pat_id"]), event_ref=event_ref, slot=sent,
                       received_at=None, broken_kind=sent.broken_kind, booked_by=BOOKED_IN_PRACTICE)
        await self.operations.mark_applied(key)
        self.db.add(row)
        await self.db.commit()
        logger.info("A CRM booking made by an earlier try was linked",
                    extra={"clinic_id": str(self.clinic.id), "apt_num": appointment_id})
        return row

    async def _find_earlier_booking(self, operation, request: dict, sent: CrmSlot) -> str | None:
        """Settle a booking whose answer never came: the contact's CRM appointment in that calendar
        at that time, not linked to another appointment, whatever its status now. None when it was
        not made, which is only said once CRM_NOT_DONE_AFTER has passed since it was sent, and the
        contact has no other appointment it could have been moved to (OutcomeNeedsPerson)."""
        booked = self._booking(sent, sent.broken_kind)
        appointments = await self._call_crm(self.crm.contact_appointments(request["contact_ref"]),
                                            operation="contact_appointments")
        same = [a.appointment_ref for a in appointments
                if not a.deleted and a.calendar_ref == booked.calendar_ref and a.start == booked.start
                and a.end == booked.end]
        linked = set(await self.db.scalars(select(Appointments.event_id).where(
            Appointments.clinic_id == self.clinic.id, Appointments.event_id.in_(same)))) if same else set()
        free = [ref for ref in same if ref not in linked]
        if len(free) > 1:
            raise ClinicProblem(CRM_DUPLICATES, f"The contact has {len(free)} {self.crm_name} appointments at "
                                f"{_shown(sent)}, so FumiSync cannot tell which one is {self.practice.name}'s. "
                                f"Cancel the extra ones in {self.crm_name}.",
                                subject=f"contact:{hash_lookup(request['contact_ref'])}")
        if free:
            await self.operations.settle_from_provider_read(
                operation, result={"appointment_ref": free[0]}, evidence=f"{self.crm_name} lists it at {_shown(sent)}")
            return free[0]
        sent_at = _as_utc(operation.created_at)
        if datetime.now(timezone.utc) - sent_at < CRM_NOT_DONE_AFTER:
            raise OutcomeNotKnownYet(f"An earlier booking in {self.crm_name} got no answer and is not listed there "
                                     "yet; it is looked for again shortly")
        moved = await self._could_be_it(appointments, sent_at)
        if moved:
            raise OutcomeNeedsPerson(
                f"An earlier booking in {self.crm_name} got no answer and is not listed at {_shown(sent)}, but the "
                f"contact has {len(moved)} other {self.crm_name} appointment(s) added since it was sent that FumiSync "
                "did not book. Staff may have moved it there: record its appointment id, or that it was not made")
        await self.operations.settle_from_provider_read(
            operation, result=None, evidence=f"{self.crm_name} does not list it at {_shown(sent)}, nor any other "
                                              "appointment of the contact added since it was sent")
        return None

    async def _could_be_it(self, appointments: list, sent_at: datetime) -> list[str]:
        """The contact's CRM appointments that could be a lost booking, moved since: added after it
        was sent (CRM_ADDED_MARGIN early), or at a time the CRM does not say, and linked to nothing
        FumiSync syncs. Deleted ones count: a booking staff deleted must not be made again unseen."""
        since = sent_at - CRM_ADDED_MARGIN
        recent = [a.appointment_ref for a in appointments if a.added_at is None or _as_utc(a.added_at) >= since]
        if not recent:
            return []
        linked = set(await self.db.scalars(select(Appointments.event_id).where(
            Appointments.clinic_id == self.clinic.id, Appointments.event_id.in_(recent))))
        return [ref for ref in recent if ref not in linked]

    async def _wait_for_our_own_booking(self, change: PracticeChange) -> None:
        """A CRM booking for this patient at this very time whose booking in the dental system is
        not settled yet (the answer was lost) may be this appointment: it waits for that to settle,
        so the CRM never gets a second copy of its own appointment."""
        pending = await self.db.scalar(
            select(Appointments.id).join(Patients, Patients.id == Appointments.pat_id)
            .where(Appointments.clinic_id == self.clinic.id, Appointments.AptNum.is_(None),
                   Patients.pat_num == change.patient_id,
                   Appointments.start_time == change.start.strftime(DATETIME_FORMAT)).limit(1))
        if pending is not None:
            raise OutcomeNotKnownYet("A CRM booking for this patient at this time is still being settled")

    async def _broken_kind(self, row: Appointments | None, change: PracticeChange) -> str | None:
        """Why it broke. Asked of the dental system once, when it turns Broken (or is first synced
        broken: row None); kept on the row after."""
        if row is not None and row.status == BROKEN and row.broken_kind is not None:
            return row.broken_kind
        if change.patient_id is None:
            return None
        broken_on = change.changed_at.date() if change.changed_at else None
        return await call_practice(self.practice, self.clinic,
                                   self.practice.broken_kind(change.appointment_id, change.patient_id,
                                                             broken_on=broken_on), operation="read_broken_kind")

    def _booking(self, slot: CrmSlot, broken_kind: str | None) -> CrmBooking:
        tz = self.clinic.clinic_timezone
        return CrmBooking(calendar_ref=slot.calendar_ref, start=clinic_moment(slot.start, tz),
                          end=clinic_moment(slot.end, tz), status=slot.status, broken_kind=broken_kind)

    def _wall(self, moment: datetime) -> datetime:
        """An exact moment the CRM sent, on the clinic's wall clock, as the dental system keeps times."""
        return moment.astimezone(zone(self.clinic.clinic_timezone)).replace(tzinfo=None)

    async def _call_crm(self, call, *, operation: str):
        return await call_crm(call, clinic=self.clinic, crm_name=self.crm_name, operation=operation,
                              blocked=f"{self.practice.name}'s changes cannot reach it",
                              refused=f"a change from {self.practice.name}")


async def call_crm(call, *, clinic: RegisteredClinics, crm_name: str, operation: str, blocked: str, refused: str):
    """Await one call to the CRM and turn its failures into the core's outcomes. blocked: what the
    clinic is told a refused key stops; refused: what the CRM refused, for its alert."""
    log_ctx = {"clinic_id": str(clinic.id), "crm": crm_name, "operation": operation}
    try:
        return await call
    except CircuitBreakerOpenError as exc:
        raise CrmUnavailable(f"{crm_name} is not answering") from exc
    except CredentialsRejected as exc:
        logger.warning("The CRM rejected the clinic's key", extra=log_ctx)
        raise ClinicProblem(CRM_CREDENTIALS, f"{crm_name} rejected the clinic's API key, so {blocked}. Update "
                            f"the {crm_name} key on the clinic's settings page.", subject="clinic") from exc
    except RequestRefused as exc:
        logger.warning("The CRM refused a request", extra={**log_ctx, "reason": str(exc)})
        raise ClinicProblem(CRM_REFUSED, f"{crm_name} refused {refused} ({operation.replace('_', ' ')}). Check the "
                            f"calendars in the clinic's chair map and the contact in {crm_name}.",
                            subject=operation) from exc
    except (TimeoutError, ConnectionError) as exc:  # ProviderUnavailable is a ConnectionError
        logger.warning("The CRM did not answer", extra={**log_ctx, "reason": str(exc)})
        raise CrmUnavailable(f"{crm_name} is unavailable") from exc


# ------------------------------------------------------------------ deciding (our own rows only)

def line_key(appointment_id: int) -> str:
    """A dental-system change's place in the clinic's line (inbound_events.event_id): later changes
    to the same appointment wait behind it and replace it, as a CRM appointment's do."""
    return f"practice:{appointment_id}"


async def linked_row(db, clinic: RegisteredClinics, appointment_id: int) -> Appointments | None:
    """Our row for the dental system's appointment: the logbook entry that links it to the CRM's."""
    return await db.scalar(select(Appointments).filter_by(clinic_id=clinic.id, AptNum=appointment_id)
                           .limit(1).execution_options(populate_existing=True))


def not_synced(clinic: RegisteredClinics, change: PracticeChange, *, system: str, crm: str) -> str | None:
    """Why an appointment we do not sync yet stays out of the CRM; None when it goes in.

    Every visit on the schedule goes in, whatever its status (owner, 2026-12-08)."""
    if change.deleted:
        return f"Deleted in {system} before it reached {crm}"
    if change.status is None:
        return f"Not a visit on {system}'s schedule (planned treatment or a patient note)"
    if change.start is None or change.chair is None:
        return f"Taken off {system}'s schedule (Unscheduled List), so it has no place on a {crm} calendar"
    if change.patient_id is None:
        return f"{system} does not say whose appointment it is"
    if not new_appointment_calendars(clinic, change.status, change.chair):
        return f"Chair {change.chair} is not in the clinic's chair map, so its appointments stay out of {crm}"
    return None


async def worth_queueing(db, clinic: RegisteredClinics, change: PracticeChange) -> bool:
    """Whether a change from the dental system's webhook can change anything in the CRM. Asked
    before it joins the clinic's line, from our own rows only, so our own changes coming back and
    appointments in chairs the clinic does not sync never fill the line or the sync log. The line
    decides again when the change's turn comes.

    A change to an appointment whose older change is still open (in the line, or in the dead
    queue) always joins (Codex review, 2026-12-08). It may undo that one: moved, then moved back
    while the line was held up (the worker restarting, the dental system asking to slow down).
    Our row does not show the older change yet, so the undo would look like nothing to do, be
    dropped, and the older change would then put its time in the CRM. Joining, it goes after the
    older one and the newest wins; a dead one is closed as superseded once it goes through.

    The change as this clinic sees it (seen_by): the webhook turns a move to another clinic into
    the appointment leaving this one before asking.

    FumiSync's own cancel of a booking the dental system did not write, made to book it again
    (practice_writes.cancelled_to_book_again), never joins: the CRM's visit is still on (review,
    2026-12-16: it cancelled the patient's visit in the CRM). Only one the system confirmed: a
    cancel FumiSync asked for and never heard back about joins as any other (review, 2026-12-17)."""
    from app.services import practice_writes  # it reaches this module through the clinic line
    if await practice_writes.cancelled_to_book_again(db, clinic, change):
        return False
    if await _older_change_open(db, clinic, change.appointment_id):
        return True
    row = await linked_row(db, clinic, change.appointment_id)
    if row is None:
        return not_synced(clinic, change, system="", crm="") is None
    if change.deleted or change.status is None:
        return row.status != BROKEN  # left the schedule: cancelled in the CRM unless it is already
    if await booked_for_another_patient(db, row, change):
        return True  # the line stops it, for a person to settle
    if reason_not_given_yet(row, change):
        return True  # the line asks the dental system again why it broke
    wanted = wanted_slot(clinic, row, change, broken_kind=row.broken_kind)
    return wanted is None or wanted != _stored(row)


def belongs_to(clinic: RegisteredClinics, change: PracticeChange) -> bool:
    """One dental-system database may hold several clinics, and its webhook sends them all. A
    change that names another clinic is not this one's; one that names none (an office without
    clinics) is."""
    return change.clinic_number is None or not clinic.clinic_number or change.clinic_number == clinic.clinic_number


def seen_by(clinic: RegisteredClinics, change: PracticeChange) -> PracticeChange:
    """The change as this clinic sees it. An appointment moved to another clinic of the same
    database left this clinic's schedule, as if deleted here (Codex review #4, 2026-12-09): its
    CRM booking is cancelled, and the clinic it moved to books it in its own CRM. Left alone, both
    clinics' CRMs would show the visit as booked."""
    return change if belongs_to(clinic, change) else replace(change, deleted=True)


def reason_not_given_yet(row: Appointments, change: PracticeChange) -> bool:
    """A change to an appointment that broke recently, in the dental system and with us, without
    the dental system saying why (no missed or cancelled code charted): it may have since."""
    if not (change.status == BROKEN and row.status == BROKEN and row.broken_kind is None):
        return False
    broke_at = row.status_changed_at or row.created_at
    return broke_at is None or datetime.now(timezone.utc) - _as_utc(broke_at) <= BREAK_REASON_FOR


async def booked_for_another_patient(db, row: Appointments, change: PracticeChange) -> bool:
    """The dental system shows the appointment under another patient than the one its CRM booking
    was made for (Codex review, 2026-12-09): two patient records merged move appointments from one
    to the other. Unknown either way (no patient in the change, or none kept for the booking): no."""
    if change.patient_id is None:
        return False
    booked_for = await db.scalar(select(Patients.pat_num).where(Patients.id == row.pat_id))
    return booked_for is not None and booked_for != change.patient_id


async def _older_change_open(db, clinic: RegisteredClinics, appointment_id: int) -> bool:
    """An earlier change to this dental-system appointment is not closed yet: waiting its turn,
    retrying, or in the dead queue."""
    return bool(await db.scalar(select(exists().where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.event_id == line_key(appointment_id),
        InboundEvent.processing_status.not_in(_CLOSED)))))


async def open_changes(db, clinic_ids: list[UUID], appointment_ids: set[int]) -> set[tuple[UUID, int]]:
    """(clinic, appointment) for each of these appointments with a change not closed yet in that
    clinic's line: its first sync may not have run, so the logbook does not link it yet."""
    if not clinic_ids or not appointment_ids:
        return set()
    keys = {line_key(appointment_id): appointment_id for appointment_id in appointment_ids}
    rows = (await db.execute(select(InboundEvent.clinic_id, InboundEvent.event_id).where(
        InboundEvent.clinic_id.in_(clinic_ids), InboundEvent.event_id.in_(list(keys)),
        InboundEvent.processing_status.not_in(_CLOSED)))).all()
    return {(clinic_id, keys[event_id]) for clinic_id, event_id in rows}


def wanted_slot(clinic: RegisteredClinics, row: Appointments, change: PracticeChange, *,
                broken_kind: str | None) -> CrmSlot | None:
    """What the CRM should show for the dental system's change; None when the chair map cannot say
    which calendar."""
    stored = _stored(row)
    start, end = change.start, change.end
    if start is None or end is None:
        # A broken appointment on the Unscheduled List has no time any more: it keeps the one it had.
        if change.status != BROKEN or stored is None:
            return None
        start, end = stored.start, stored.end
    calendar = crm_calendar_for(clinic, status=change.status, chair=change.chair, current=row.calendar_id)
    if calendar is None:
        return None
    return CrmSlot(calendar, start, end, change.status, broken_kind)


def _stored(row: Appointments) -> CrmSlot | None:
    """What the two systems last agreed on, as kept on the row; None when it cannot be read."""
    try:
        return CrmSlot(row.calendar_id, datetime.strptime(row.start_time.strip(), DATETIME_FORMAT),
                       datetime.strptime(row.end_time.strip(), DATETIME_FORMAT), row.status, row.broken_kind)
    except (AttributeError, ValueError):
        return None


def _take(row: Appointments, slot: CrmSlot, *, broken_kind: str | None) -> None:
    """Record on the row that both systems now show the slot, in the same words and formats the
    CRM's own webhook is compared in, so our change coming back from the CRM is seen as no change."""
    count_move(row, slot.start.strftime(DATETIME_FORMAT))
    if row.status != slot.status:
        row.previous_status = row.status
        row.status = slot.status
        row.status_changed_at = datetime.now(timezone.utc)
    row.date = slot.start.date().isoformat()
    row.start_time = slot.start.strftime(DATETIME_FORMAT)
    row.end_time = slot.end.strftime(DATETIME_FORMAT)
    row.calendar_id = slot.calendar_ref
    row.broken_kind = broken_kind if slot.status == BROKEN else None


def _new_row(clinic: RegisteredClinics, appointment_id: int, *, pat_id: UUID, event_ref: str, slot: CrmSlot,
             received_at: datetime | None, broken_kind: str | None, booked_by: str | None,
             booked_at: datetime | None = None, new_patient: bool | None = None) -> Appointments:
    """The logbook row linking a dental-system appointment to the CRM's, holding the slot both show.
    broken_kind: the dental system's own answer (None: not said yet), when it was asked; a booking
    linked from the journal keeps what was sent. booked_by, booked_at, new_patient: for the
    dashboard (Appointments)."""
    row = Appointments(clinic_id=clinic.id, pat_id=pat_id, AptNum=appointment_id, event_id=event_ref,
                       status=slot.status, status_changed_at=datetime.now(timezone.utc), date="", start_time="",
                       end_time="", calendar_id="", last_event_received_at=received_at, booked_by=booked_by,
                       booked_at=booked_at, new_patient=new_patient, times_moved=0)
    _take(row, slot, broken_kind=broken_kind)
    return row


def learn_visit(row: Appointments, change: PracticeChange, entered: datetime | None) -> None:
    """What the dental system says about the visit itself, kept for the dashboard. A first visit
    is never unmarked once known: an appointment FumiSync booked reads as not new there, which
    only means FumiSync did not say so. When it was booked is kept for a row that does not know."""
    if change.new_patient is not None and not row.new_patient:
        row.new_patient = change.new_patient
    if row.booked_at is None and entered is not None:
        row.booked_at = entered


def _as_request(slot: CrmSlot) -> dict:
    """A slot as the journal keeps it (wall-clock times as text)."""
    return {"calendar_ref": slot.calendar_ref, "start": slot.start.strftime(DATETIME_FORMAT),
            "end": slot.end.strftime(DATETIME_FORMAT), "status": slot.status, "broken_kind": slot.broken_kind}


def _sent_slot(request: dict) -> CrmSlot:
    return CrmSlot(request["calendar_ref"], datetime.strptime(request["start"], DATETIME_FORMAT),
                   datetime.strptime(request["end"], DATETIME_FORMAT), request["status"], request.get("broken_kind"))


def _shown(slot: CrmSlot | None) -> str:
    if slot is None:
        return "(time unknown)"
    return f"{slot.start:%Y-%m-%d %H:%M} to {slot.end:%H:%M}, {slot.status}"


def _as_utc(value: datetime) -> datetime:
    # SQLite (tests) gives back naive datetimes; PostgreSQL gives aware ones.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
