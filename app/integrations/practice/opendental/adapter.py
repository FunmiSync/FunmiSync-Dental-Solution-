"""OpenDental as a PracticeSystem: the core's actions in OpenDental's language.

PatNum and AptNum are OpenDental's patient and appointment ids; an "operatory" (Op) is
a chair; a booking's length is its Pattern, one "X" per 5 minutes; times are written
"YYYY-MM-DD HH:MM:SS"; the clinic's ClinicNum goes on every call (the client adds it).
AptStatus is the appointment's state ("Scheduled", "Complete", "Broken", ...): the core sends
it as the CRM workflow gives it, so it is passed through as OpenDental writes it.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.domain import eligibility
from app.domain.appointment_status import CANCELLED, NO_SHOW
from app.domain.errors import IncompleteAnswer, NotFound, UnexpectedAnswer
from app.domain.ids import exact_id
from app.integrations.practice.opendental.client import openDentalApi
from app.integrations.practice.opendental.scheduling import fmt, pattern_for
from app.integrations.practice.ports import (
    OTHER_RELATIONSHIP, ChairBooking, CoverageOnFile, FeedState, InsuranceCarrier, NewAppointment, PatientDetails,
    PracticeAppointment, PracticePatient,
)
from app.integrations.practice.opendental.schemas import Appointments_create, Appointments_update, create_commslogs, create_pop_ups
from app.schemas.api import patient_model


class OpenDentalPractice:
    name = "OpenDental"

    def __init__(self, client: openDentalApi):
        self.client = client

    @classmethod
    def for_clinic(cls, clinic, keys, *, allow_switched_off: bool = False) -> "OpenDentalPractice":
        """The clinic's OpenDental, with these keys (developer_key, customer_key).
        allow_switched_off: only to stop the changes OpenDental sends a switched-off clinic."""
        return cls(openDentalApi(clinic, keys, allow_switched_off=allow_switched_off))

    # -------------------------------------------------- its changes, sent to FumiSync

    async def connect_feed(self, *, url: str, computer: str, start: datetime | None = None) -> FeedState:
        """One subscription per watched table, posting to url from that computer every
        POLLING_SECONDS. A new one sends every row changed since start (DateTimeStart, on
        OpenDental's clock), or from now without one; never the appointments already there. One
        that exists keeps its own DateTimeStart, which OpenDental moves on at each delivery.

        delivered_until: the earliest DateTimeStart of the watched tables' subscriptions, None
        when one of them was just made (it has delivered nothing) or does not show it."""
        ours = await self._subscriptions(url)
        problems, delivered = [], []
        for table in WATCHED_TABLES:
            same = [item for item in ours if item.table == table]
            for extra in same[1:]:  # a copy would post every change twice
                await self.client.delete_subscription(extra.number)
            if not same:
                body = {"EndPointUrl": url, "Workstation": computer, "WatchTable": table,
                        "PollingSeconds": POLLING_SECONDS}
                if start is not None:
                    body["DateTimeStart"] = start.strftime(fmt)
                await self.client.create_subscription(body)
                delivered.append(None)
                continue
            kept = same[0]
            if kept.computer != computer or kept.polling_seconds != POLLING_SECONDS:
                await self.client.update_subscription(kept.number, {"Workstation": computer,
                                                                    "PollingSeconds": POLLING_SECONDS})
            if kept.problem and kept.problem not in problems:
                problems.append(kept.problem)
            delivered.append(kept.delivered_until)
        for other in ours:  # anything else posting to our URL (a screen event) is not ours to keep
            if other.table not in WATCHED_TABLES:
                await self.client.delete_subscription(other.number)
        return FeedState(connected=True, problem="; ".join(problems) or None,
                         delivered_until=None if None in delivered else min(delivered))

    async def disconnect_feed(self, *, url: str) -> int:
        ours = await self._subscriptions(url)
        for item in ours:
            await self.client.delete_subscription(item.number)
        return len(ours)

    async def _subscriptions(self, url: str) -> list["_Subscription"]:
        """The subscriptions posting to url: FumiSync's for this clinic. Another program's, or
        another clinic's sharing this OpenDental, post elsewhere and are left alone."""
        rows = _records(await self.client.list_subscriptions(), "the list of subscriptions")
        return [item for item in map(_subscription, rows) if _same_url(item.url, url)]

    async def check_keys(self) -> None:
        await self.client.list_operatories()

    async def scheduled_events(self, first_day: date, last_day: date) -> list[dict]:
        # As its webhook sends them: a whole row each, under the table it comes from. A row it
        # cannot read is left for the reader to refuse, as the webhook's are.
        rows = await _every_page(lambda offset: self.client.get_appointments_between(
            first_day.isoformat(), last_day.isoformat(), offset=offset), _as_it_came, _row_number,
            pages=FIRST_LOAD_PAGES, what="the appointments of the first load")
        if rows is None:
            raise IncompleteAnswer(f"OpenDental has more appointments from {first_day} to {last_day} than "
                                   f"FumiSync reads in one first load ({FIRST_LOAD_PAGES * PAGE_SIZE})")
        return [{"table": APPOINTMENT_ROWS, "row": row} for row in rows]

    async def find_patients(self, *, last_name: str, birth_date: str) -> list[PracticePatient]:
        patients = await _every_page(lambda offset: self.client.search_patients(
            last_name=last_name, date_of_birth=birth_date, offset=offset), _patient, _patient_id,
            pages=PATIENT_SEARCH_PAGES, what="a patient search")
        if patients is None:
            # Never part of the list: a second identical patient further on would go unseen.
            raise IncompleteAnswer("OpenDental found more patients with this last name and birth date "
                                   "than can be read")
        return patients

    async def create_patient(self, patient: patient_model) -> int:
        created = await self.client.create_patient(patient_data=patient)
        # Refused, the journal records the outcome as unknown: the patient may exist all the same.
        return _exact_id(created.get("PatNum") if isinstance(created, dict) else None, "the new patient", "PatNum")

    async def patient(self, patient_id: int) -> PatientDetails | None:
        try:
            row = await self.client.get_patient(patient_id)
        except NotFound:
            return None
        if not isinstance(row, dict):
            raise UnexpectedAnswer(f"OpenDental answered a patient read with {type(row).__name__}, not a record")
        if exact_id(row.get("PatNum")) != patient_id:
            raise UnexpectedAnswer("OpenDental answered a patient read with another patient")
        return PatientDetails(patient_id=patient_id, first_name=_text(row.get("FName")),
                              last_name=_text(row.get("LName")), birth_date=_day(row.get("Birthdate")),
                              mobile_phone=_text(row.get("WirelessPhone")), email=_text(row.get("Email")))

    # -------------------------------------------------- insurance on file (read only)

    async def coverages(self, patient_id: int) -> list[CoverageOnFile]:
        """The plans on the patient's Family Module, the primary first. OpenDental answers a
        patient it does not have with 404: no plans, as for one with none."""
        try:
            rows = _records(await self.client.get_patient_insurance(patient_id), "a patient's insurance")
        except NotFound:
            return []
        return sorted((_coverage(row, patient_id) for row in rows), key=lambda coverage: coverage.order)

    async def mark_verified(self, coverage_id: int, on: date) -> None:
        """Sets "Eligibility Last Verified" on the patient's plan (Family Module, Insurance Plan
        window): the one thing eligibility writes to OpenDental."""
        await self.client.set_eligibility_verified(coverage_id, on.isoformat())

    async def carrier(self, carrier_id: int) -> InsuranceCarrier | None:
        try:
            row = await self.client.get_carrier(carrier_id)
        except NotFound:
            return None
        if not isinstance(row, dict):
            raise UnexpectedAnswer(f"OpenDental answered a carrier read with {type(row).__name__}, not a record")
        if exact_id(row.get("CarrierNum")) != carrier_id:
            raise UnexpectedAnswer("OpenDental answered a carrier read with another carrier")
        return InsuranceCarrier(carrier_id=carrier_id, name=_text(row.get("CarrierName")),
                                payer_id=_text(row.get("ElectID")))

    async def broken_kind(self, appointment_id: int, patient_id: int, *, broken_on: date | None) -> str | None:
        """OpenDental charts D9986 (missed) or D9987 (cancelled) when staff break an appointment, if
        the office's "Broken appointment procedure type" is set. Looked for on the appointment
        first, then among the patient's procedures charted the day it was broken."""
        charted = await self._procedures(f"appointment {appointment_id}'s procedures", AptNum=appointment_id)
        on_it = [p for p in charted if p.appointment_id == appointment_id and p.code in BROKEN_CODES]
        if not on_it and broken_on is not None:
            charted = await self._procedures("the patient's procedures", PatNum=patient_id,
                                             ProcDate=broken_on.isoformat())
            # Not one charted against another of the patient's appointments broken that day.
            on_it = [p for p in charted if p.patient_id == patient_id and p.code in BROKEN_CODES and p.day == broken_on
                     and p.appointment_id in (None, appointment_id)]
        if not on_it:
            return None
        return BROKEN_CODES[max(on_it, key=lambda p: p.procedure_id).code]  # the latest, if staff broke it twice

    async def _procedures(self, what: str, **filters) -> list["_Procedure"]:
        procedures = await _every_page(lambda offset: self.client.get_procedurelogs(offset=offset, **filters),
                                       _procedure, lambda p: p.procedure_id, pages=PROCEDURE_PAGES, what=what)
        return procedures or []  # too many to read: the kind is not known, and the appointment is still broken

    async def chair_bookings(self, chair: int, day: date) -> list[ChairBooking]:
        text = day.isoformat()
        bookings = await _every_page(lambda offset: self.client.get_appointments_in_operatory(
            str(chair), text, text, offset=offset), _booking, _appointment_id,
            pages=CHAIR_DAY_PAGES, what=f"chair {chair}'s day")
        if bookings is None:
            raise IncompleteAnswer(f"OpenDental did not return all of chair {chair} on {text}")
        return bookings

    async def patient_bookings(self, patient_id: int) -> list[ChairBooking] | None:
        bookings = await _every_page(lambda offset: self.client.get_patient_appointments(patient_id, offset=offset),
                                     _booking, _appointment_id, pages=PATIENT_PAGES, what="a patient's appointments")
        if bookings is None:
            return None
        # Only this patient's: an older OpenDental may ignore the PatNum filter.
        return [booking for booking in bookings if booking.patient_id == patient_id]

    async def appointment(self, appointment_id: int) -> PracticeAppointment | None:
        try:
            row = await self.client.get_appointment(Aptnum=appointment_id)
        except NotFound:
            return None  # deleted in OpenDental
        if not isinstance(row, dict):
            raise UnexpectedAnswer(f"OpenDental answered an appointment read with {type(row).__name__}, not a record")
        booking = _booking(row)
        if booking.appointment_id != appointment_id:
            raise UnexpectedAnswer("OpenDental answered an appointment read with another appointment")
        if not booking.status:
            raise UnexpectedAnswer("OpenDental sent an appointment without its AptStatus")
        return PracticeAppointment(
            appointment_id=appointment_id, patient_id=booking.patient_id,
            chair=exact_id(row.get("Op")),  # 0: in no chair
            start=booking.start, end=booking.end, status=booking.status, completed=booking.status == COMPLETE,
            # Both on OpenDental's own clock, in a timezone its documentation does not give.
            changed_at=_local_time(row.get("DateTStamp")), read_at=_local_time(row.get("serverDateTime")),
            clinic_number=exact_id(row.get("ClinicNum")))  # 0 (no clinic) reads as None: not said

    async def create_appointment(self, appointment: NewAppointment) -> int:
        body = Appointments_create(PatNum=appointment.patient_id, Pattern=pattern_for(appointment.start, appointment.end),
                                   AptDateTime=appointment.start.strftime(fmt), Op=str(appointment.chair),
                                   Note=appointment.note, AptStatus=appointment.status)
        result = await self.client.create_appointments(appointment_data=body)
        return _exact_id(result.get("AptNum") if isinstance(result, dict) else None, "the new appointment", "AptNum")

    async def move_appointment(self, appointment_id: int, *, chair: int, start: datetime, end: datetime,
                               status: str, note: str | None = None) -> None:
        body = Appointments_update(Pattern=pattern_for(start, end), AptDateTime=start.strftime(fmt), Op=str(chair),
                                   AptStatus=status, Note=note)
        await self.client.update_appointment(Aptnum=appointment_id, appointment_data=body)

    async def replace_note(self, appointment_id: int, note: str) -> None:
        await self.client.update_appointment_note(Aptnum=appointment_id, note=note)

    async def add_comm_log(self, patient_id: int, text: str) -> None:
        await self.client.create_commslog(comms_logs=create_commslogs(commlogs=text, PatNum=patient_id))

    async def add_popup(self, patient_id: int, text: str) -> None:
        await self.client.create_pops(pops=create_pop_ups(pop_ups=text, PatNum=patient_id))


# The AptStatus of a visit that took place; its procedures are charted against it.
COMPLETE = "Complete"

# OpenDental returns a list at most PAGE_SIZE rows at a time; Offset asks for the next page
# (https://www.opendental.com/site/apiimplementation.html). Its local API may send up to
# 1000 at a time: a page shorter than 100 is the last one for both.
PAGE_SIZE = 100

# After this many pages, say the list is incomplete rather than guess: a patient with that
# many appointments, a chair with that many in one day, that many patients sharing a last
# name and birth date, or a system ignoring the filters.
PATIENT_PAGES = 10
CHAIR_DAY_PAGES = 10
PATIENT_SEARCH_PAGES = 10
PROCEDURE_PAGES = 10
# A clinic's first load: 100 pages are 10,000 appointments in its 60 days, about 160 a day.
FIRST_LOAD_PAGES = 100

# The tables FumiSync's subscriptions watch, and how often OpenDental looks for their changes:
# every 30 seconds (owner, 2026-12-08), so a front-desk change reaches the CRM within about a
# minute without the office's database being asked every few seconds.
APPOINTMENT_ROWS = "Appointment"  # how OpenDental's webhook names its table (events reads it)
WATCHED_TABLES = (APPOINTMENT_ROWS, "AppointmentDeleted")
POLLING_SECONDS = 30
# Once it can deliver again after failing, OpenDental re-sends the changes of the last three days
# at most (its API events guide): what it failed to deliver before then never comes.
REPLAYS_FOR = timedelta(days=3)


@dataclass(frozen=True)
class _Subscription:
    number: int
    url: str
    table: str
    computer: str
    polling_seconds: int | None
    problem: str | None  # OpenDental's FailureReason while its sends keep failing
    # DateTimeStart: OpenDental sets it to the time it polled whenever a delivery succeeds, and
    # leaves it when one fails, so every change made before it has been delivered.
    delivered_until: datetime | None


def _subscription(row: dict) -> _Subscription:
    number = exact_id(row.get("SubscriptionNum"))
    if number is None:
        raise UnexpectedAnswer("OpenDental listed a subscription without its SubscriptionNum")
    failures = row.get("SubsequentFailures")
    failing = isinstance(failures, int) and not isinstance(failures, bool) and failures > 0
    delivered_until = _local_time(row.get("DateTimeStart"))
    problem = None
    if failing:
        problem = _text(row.get("FailureReason")) or "OpenDental could not deliver its last changes"
        last_failure = _local_time(row.get("DateTimeLastFailure"))
        if delivered_until and last_failure and last_failure - delivered_until > REPLAYS_FOR:
            problem += (f". Nothing has been delivered since {delivered_until:%Y-%m-%d %H:%M}, and OpenDental "
                        "re-sends only the last three days of changes once it can: appointments changed before "
                        f"{last_failure - REPLAYS_FOR:%Y-%m-%d %H:%M} must be checked by hand")
    polling = row.get("PollingSeconds")
    return _Subscription(number=number, url=_text(row.get("EndPointUrl")) or "", table=_text(row.get("WatchTable")) or "",
                         computer=_text(row.get("Workstation")) or "",
                         polling_seconds=polling if isinstance(polling, int) and not isinstance(polling, bool) else None,
                         problem=problem, delivered_until=delivered_until)


def _same_url(saved: str, url: str) -> bool:
    return saved.rstrip("/") == url.rstrip("/")


# The procedures OpenDental charts when staff break an appointment, and what each one means.
BROKEN_CODES = {"D9986": NO_SHOW, "D9987": CANCELLED}


@dataclass(frozen=True)
class _Procedure:
    procedure_id: int
    patient_id: int | None
    appointment_id: int | None
    code: str
    day: date | None


async def _every_page(read_page, read_row, id_of, *, pages: int, what: str) -> list | None:
    """Every record of a list OpenDental sends a page at a time; None when they could not all
    be read. read_page(offset) asks for the page starting at that row; read_row turns a row
    into the core's record, and id_of gives that record's id.

    The last page is the first with fewer than PAGE_SIZE rows (OpenDental's own rule). A system
    that ignores Offset sends the first page again and again, so it reaches the limit: None.
    A record on two pages (the list changed while being read) is kept once."""
    records: list = []
    seen: set[int] = set()
    offset = 0
    for _ in range(pages):
        page = _records(await read_page(offset), what)
        for record in map(read_row, page):
            if id_of(record) not in seen:
                seen.add(id_of(record))
                records.append(record)
        if len(page) < PAGE_SIZE:
            return records
        offset += len(page)
    return None


def _as_it_came(row: dict) -> dict:
    return row


def _row_number(row: dict) -> int | None:
    return exact_id(row.get("AptNum"))


def _appointment_id(booking: ChairBooking) -> int:
    return booking.appointment_id


def _patient_id(patient: PracticePatient) -> int:
    return patient.patient_id


def _records(answer, what: str) -> list[dict]:
    """OpenDental's answer to a list read: a list of records, [] when nothing was found.
    Anything else is refused, never read as empty."""
    if not isinstance(answer, list):
        raise UnexpectedAnswer(f"OpenDental answered {what} with {'null' if answer is None else type(answer).__name__}, "
                               "not a list")
    if not all(isinstance(row, dict) for row in answer):
        raise UnexpectedAnswer(f"OpenDental answered {what} with a list that holds something other than records")
    return answer


def _exact_id(value, what: str, field: str) -> int:
    """An OpenDental id exactly as sent (domain.ids.exact_id); anything else is refused."""
    number = exact_id(value)
    if number is None:
        raise UnexpectedAnswer(f"OpenDental sent {what} without a readable {field}")
    return number


def _patient(row: dict) -> PracticePatient:
    # The PatNum is what we link to: without it, a matching name would be linked to patient 0.
    # A missing name or birth date only means no match, which a person then sorts out.
    return PracticePatient(patient_id=_exact_id(row.get("PatNum"), "a patient", "PatNum"),
                           first_name=str(row.get("FName") or ""), last_name=str(row.get("LName") or ""),
                           birth_date=str(row.get("Birthdate") or "")[:10])


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _true(value) -> bool:
    """OpenDental writes its yes/no fields as the words "true" and "false"."""
    return value is True or _text(value).lower() == "true"


# OpenDental's patplan.Relationship, in the insurers' words. Self is not here: the patient holds
# the plan. The rest (Employee, HandicapDep, InjuredPlaintiff, Dependent) have no word insurers
# take in an eligibility question.
RELATIONSHIPS = {"spouse": eligibility.SPOUSE, "child": eligibility.CHILD,
                 "lifepartner": eligibility.OTHER_ADULT, "signifother": eligibility.OTHER_ADULT}


def _coverage(row: dict, patient_id: int) -> CoverageOnFile:
    """One row of a patient's Family Module insurance.

    PatID is "an optional patient ID which overrides Subscriber ID on eclaims": the patient's own
    member ID, when the insurer gave them one. Without it the plan goes by the subscriber's."""
    holder = exact_id(row.get("Subscriber"))
    relationship = _text(row.get("Relationship")).lower()
    own = holder == patient_id or relationship == "self"
    own_id = _text(row.get("PatID"))
    return CoverageOnFile(
        coverage_id=_exact_id(row.get("PatPlanNum"), "a patient's insurance", "PatPlanNum"),
        order=exact_id(row.get("Ordinal")) or 1,
        medical=_true(row.get("IsMedical")),
        carrier_id=exact_id(row.get("CarrierNum")) or None,
        carrier_name=_text(row.get("CarrierName")),
        member_id=own_id or _text(row.get("SubscriberID")),
        own_member_id=own or bool(own_id),
        policyholder_id=holder or None,
        relationship=None if own else RELATIONSHIPS.get(relationship, OTHER_RELATIONSHIP),
        group_number=_text(row.get("GroupNum")),
        pending=_true(row.get("IsPending")),
    )


def _day(value) -> str:
    """A date as YYYY-MM-DD; "" when missing or unset (OpenDental writes 0001-01-01)."""
    text = _text(value)[:10]
    try:
        return text if date.fromisoformat(text).year > 1900 else ""
    except ValueError:
        return ""


def _procedure(row: dict) -> _Procedure:
    day = _day(row.get("ProcDate"))
    return _Procedure(procedure_id=_exact_id(row.get("ProcNum"), "a procedure", "ProcNum"),
                      patient_id=exact_id(row.get("PatNum")), appointment_id=exact_id(row.get("AptNum")),
                      code=_text(row.get("procCode")).upper(), day=date.fromisoformat(day) if day else None)


def _local_time(value) -> datetime | None:
    """A time OpenDental stamped on its own clock (SecDateTEntry, DateTStamp, serverDateTime);
    None when missing or unset (OpenDental writes 0001-01-01 for unset)."""
    try:
        stamped = datetime.strptime(str(value).strip(), fmt)
    except ValueError:
        return None
    return stamped if stamped.year > 1900 else None


def _booking(row: dict) -> ChairBooking:
    """An appointment as the core reads it. Its number, time and length are required: an
    appointment without a length (Pattern) would overlap nothing, so its slot would look free."""
    appointment_id = _exact_id(row.get("AptNum"), "an appointment", "AptNum")
    try:
        start = datetime.strptime(str(row.get("AptDateTime")).strip(), fmt)
    except ValueError as exc:
        raise UnexpectedAnswer("OpenDental sent an appointment without a readable AptDateTime") from exc
    pattern = row.get("Pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        raise UnexpectedAnswer("OpenDental sent an appointment without its length (Pattern)")
    patient = row.get("PatNum")
    no_patient = patient is None or (isinstance(patient, str) and not patient.strip())
    patient_id = None if no_patient else _exact_id(patient, "an appointment", "PatNum")
    status = row.get("AptStatus")
    return ChairBooking(appointment_id=appointment_id, patient_id=patient_id, start=start,
                        end=start + timedelta(minutes=5 * len(pattern.strip())),
                        entered_at=_local_time(row.get("SecDateTEntry")),
                        status=status.strip() if isinstance(status, str) and status.strip() else None)
