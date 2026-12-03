"""OpenDental as a PracticeSystem: the core's actions in OpenDental's language.

PatNum and AptNum are OpenDental's patient and appointment ids; an "operatory" (Op) is
a chair; a booking's length is its Pattern, one "X" per 5 minutes; times are written
"YYYY-MM-DD HH:MM:SS"; the clinic's ClinicNum goes on every call (the client adds it).
AptStatus is the appointment's state ("Scheduled", "Complete", "Broken", ...): the core sends
it as the CRM workflow gives it, so it is passed through as OpenDental writes it.
"""
from datetime import date, datetime, timedelta

from app.domain.errors import IncompleteAnswer, NotFound, UnexpectedAnswer
from app.domain.ids import exact_id
from app.integrations.practice.opendental.client import openDentalApi
from app.integrations.practice.opendental.scheduling import fmt, pattern_for
from app.integrations.practice.ports import ChairBooking, NewAppointment, PracticeAppointment, PracticePatient
from app.integrations.practice.opendental.schemas import Appointments_create, Appointments_update, create_commslogs, create_pop_ups
from app.schemas.api import patient_model


class OpenDentalPractice:
    name = "OpenDental"

    def __init__(self, client: openDentalApi):
        self.client = client

    async def check_keys(self) -> None:
        await self.client.list_operatories()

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
            changed_at=_local_time(row.get("DateTStamp")), read_at=_local_time(row.get("serverDateTime")))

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
