"""Dentrix, Eaglesoft and Dentrix Enterprise as PracticeSystems, reached through NexHealth's Synchronizer.

Each is the same adapter with its own name: NexHealth speaks one language for all of them. Its words:
- an appointment's id, patient_id, operatory_id (a chair) and provider_id (the dentist) are
  NexHealth's own numbers, never the dental system's (foreign_id);
- times are moments in UTC; the core's are the clinic's wall-clock times, so every time is read
  and written in the clinic's timezone;
- there is no status word. cancelled and patient_missed are the core's Broken (cancelled, or a
  no-show), checked_out is Complete, anything else Scheduled. An "unavailable" appointment is a
  block of time on the schedule: it holds its chair, but it is no visit and is never synced.

NexHealth writes asynchronously: a new appointment is answered at once (201, with its id), and the
program on the office's server writes it to the dental system on its next cycle, while the server
is on. A write whose appointment has started by then is dropped (NexHealth's docs), so FumiSync
never sends an appointment that has already started.

A new appointment needs its dentist (provider_id). The clinic chooses one per CRM calendar on its
settings page (clinic_integrations.dentists); a chair books with the dentist of the calendar it is
mapped to.

A patient's insurance is read too (coverages): NexHealth copies it from the dental system once
that is switched on for FumiSync's key (its "financial data"; on in the sandbox). Nothing about
insurance is ever written.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from app.domain import eligibility, insurers
from app.domain.appointment_status import BROKEN, CANCELLED, COMPLETE, NO_SHOW, SCHEDULED
from app.domain.errors import IncompleteAnswer, NotFound, RequestRefused, UnexpectedAnswer
from app.domain.ids import exact_id
from app.integrations.practice.nexhealth.client import NexHealthApi
from app.integrations.practice.ports import (
    OTHER_RELATIONSHIP, ChairBooking, CoverageOnFile, NewAppointment, PatientDetails, PracticeAppointment,
    PracticePatient,
)
from app.schemas.api import patient_model
from app.services.clinic_connections import PRACTICE
from app.services.clinic_time import zone

logger = logging.getLogger(__name__)

# After this many pages of 1,000, say the list is incomplete rather than guess.
CHAIR_DAY_PAGES = 2
PATIENT_PAGES = 2
FIRST_LOAD_PAGES = 30   # 30,000 appointments in a clinic's 60 days
# A patient's appointments are read in this window: NexHealth reads appointments by when they
# start, never all of them. The core looks among them for one staff booked or moved.
PATIENT_PAST = timedelta(days=365)
PATIENT_FUTURE = timedelta(days=2 * 365)
NOTE_LIMIT = 128        # NexHealth writes at most 128 characters of a note
# A plan whose priority NexHealth left empty comes after every plan that has one.
NO_PRIORITY = 1_000_000
# NexHealth's subscription_relation, in the insurers' words. "self" is not here: the patient holds
# the plan. The rest (employee, handicap_dep, injured_plaintiff, dependent, other) have no word
# insurers take in an eligibility question.
RELATIONSHIPS = {"spouse": eligibility.SPOUSE, "child": eligibility.CHILD,
                 "life_partner": eligibility.OTHER_ADULT, "signif_other": eligibility.OTHER_ADULT}
HOLDS_THE_PLAN = "self"
DENTAL = "dental"


@dataclass(frozen=True)
class Chair:
    """A chair (operatory) as the clinic's settings page offers it."""
    chair_id: int
    code: str       # as the dental system names it, e.g. "OP1"
    name: str       # its display name when it has one, else its code
    active: bool


@dataclass(frozen=True)
class Dentist:
    """A provider bookings can be made with."""
    provider_id: int
    name: str


@dataclass(frozen=True)
class Visit:
    """One NexHealth appointment in the core's words, its times on the clinic's wall clock."""
    appointment_id: int
    patient_id: int | None
    chair: int | None
    start: datetime
    end: datetime
    status: str | None        # None: a block of time, or a deleted appointment: never synced
    broken_kind: str | None   # NO_SHOW or CANCELLED when Broken
    changed_at: datetime | None
    entered_at: datetime | None
    new_patient: bool | None
    deleted: bool
    written: bool             # the dental system has it (foreign_id): False while the write waits


def read_visit(row: dict, tz) -> Visit:
    """A NexHealth appointment row as the core reads it. Its id and times are required: an
    appointment without them would hold no slot, so a taken chair would look free."""
    appointment_id = exact_id(row.get("id"))
    if appointment_id is None:
        raise UnexpectedAnswer("The dental system sent an appointment without its id")
    start, end = local_time(row.get("start_time"), tz), local_time(row.get("end_time"), tz)
    if start is None or end is None:
        raise UnexpectedAnswer("The dental system sent an appointment without readable start and end times")
    patient = row.get("patient_id")
    patient_id = exact_id(patient)
    if patient is not None and patient_id is None:
        raise UnexpectedAnswer("The dental system sent an appointment with an unreadable patient_id")
    missed, cancelled = row.get("patient_missed") is True, row.get("cancelled") is True
    deleted = row.get("deleted") is True
    if deleted or row.get("unavailable") is True:
        status = None
    elif cancelled or missed:
        status = BROKEN
    elif row.get("checked_out") is True:
        status = COMPLETE
    else:
        status = SCHEDULED
    new_patient = row.get("is_new_clients_patient")
    return Visit(appointment_id=appointment_id, patient_id=patient_id, chair=exact_id(row.get("operatory_id")),
                 start=start, end=end, status=status,
                 broken_kind=(NO_SHOW if missed else CANCELLED) if status == BROKEN else None,
                 changed_at=local_time(row.get("updated_at"), tz), entered_at=local_time(row.get("created_at"), tz),
                 new_patient=new_patient if isinstance(new_patient, bool) else None, deleted=deleted,
                 written=bool(row.get("foreign_id")))


def local_time(value, tz) -> datetime | None:
    """A NexHealth moment ("2026-12-01T14:00:00.000Z") on the clinic's wall clock (naive)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(tz).replace(tzinfo=None)


def moment(wall: datetime, tz) -> datetime:
    """A clinic wall-clock time as the moment it stands for."""
    return wall.replace(tzinfo=tz)


def day_window(first_day: date, last_day: date, tz) -> tuple[datetime, datetime]:
    """From the start of first_day to the end of last_day, on the clinic's calendar."""
    return (datetime.combine(first_day, time.min, tzinfo=tz),
            datetime.combine(last_day + timedelta(days=1), time.min, tzinfo=tz))


def chair_dentists(clinic) -> dict[int, int]:
    """Each chair's dentist: the one chosen for the CRM calendar the chair is mapped to
    (clinic_integrations.dentists). A chair mapped to calendars with different dentists books
    with the dentist of its Scheduled calendar."""
    practice = clinic.connection(PRACTICE)
    dentists = practice.dentists if practice is not None and isinstance(practice.dentists, dict) else {}
    chair_map = clinic.operatory_calendar_map if isinstance(clinic.operatory_calendar_map, dict) else {}
    by_chair: dict[int, int] = {}
    statuses = sorted(chair_map, key=lambda status: status != SCHEDULED)
    for status in statuses:
        for item in chair_map.get(status) or []:
            dentist = exact_id(dentists.get(str(item.get("calendar_id"))))
            if dentist is None:
                continue
            for chair in item.get("operatories") or []:
                if exact_id(chair) is not None:
                    by_chair.setdefault(int(chair), dentist)
    return by_chair


class NexHealthPractice:
    """The adapter; Dentrix, Eaglesoft and Dentrix Enterprise each name it (below)."""
    name = "NexHealth"   # every subclass names its dental system: this one is never shown
    provider = "nexhealth"
    # NexHealth books only scheduled appointments, and changes one only once the program on the
    # clinic's server has written it: a CRM appointment already cancelled, missed or done is not
    # booked (AppointmentService.book).
    books_any_status = False
    # What NexHealth accepts is written into the dental system later, by the program on the
    # clinic's server; NexHealth says by webhook whether it was (services.practice_writes).
    writes_later = True

    def __init__(self, client: NexHealthApi, *, tz, dentists: Mapping[int, int]):
        self.client = client
        self.tz = tz
        self.chair_dentists = dict(dentists)  # not self.dentists: that is the method below

    @classmethod
    def for_clinic(cls, clinic, keys, *, allow_switched_off: bool = False) -> "NexHealthPractice":
        """The clinic's location, with its keys (subdomain, location_id)."""
        return cls(NexHealthApi(clinic, keys, system=cls.name, allow_switched_off=allow_switched_off),
                   tz=zone(clinic.clinic_timezone), dentists=chair_dentists(clinic))

    def _now(self) -> datetime:
        return datetime.now(timezone.utc).astimezone(self.tz).replace(tzinfo=None)

    async def check_keys(self) -> None:
        location = await self.client.location(read_tries=1, timeout=8.0)
        if exact_id(location.get("id")) != self.client.location_id:
            raise UnexpectedAnswer(f"{self.name} answered with another location than the clinic's")

    async def chairs(self) -> list[Chair]:
        """Every chair of the clinic's location, switched-off ones too. Raises UnexpectedAnswer
        when there are more than FumiSync reads (5,000)."""
        rows = await self.client.operatories()
        if rows is None:
            raise UnexpectedAnswer(f"{self.name} lists more chairs than FumiSync reads")
        chairs = []
        for row in rows:
            chair_id = exact_id(row.get("id"))
            if chair_id is None:
                continue
            code = _text(row.get("name")) or str(chair_id)
            chairs.append(Chair(chair_id, code, _text(row.get("display_name")) or code, row.get("active") is not False))
        return sorted(chairs, key=lambda chair: (chair.code.lower(), chair.chair_id))

    async def dentists(self) -> list[Dentist]:
        """The location's providers still working (inactive ones left out), by name."""
        rows = await self.client.providers()
        if rows is None:
            raise UnexpectedAnswer(f"{self.name} lists more dentists than FumiSync reads")
        found = []
        for row in rows:
            provider_id = exact_id(row.get("id"))
            if provider_id is None or row.get("inactive") is True:
                continue
            name = (_text(row.get("display_name")) or _text(row.get("name"))
                    or " ".join(filter(None, (_text(row.get("first_name")), _text(row.get("last_name")))))
                    or str(provider_id))
            found.append(Dentist(provider_id, name))
        return sorted(found, key=lambda dentist: (dentist.name.lower(), dentist.provider_id))

    async def scheduled_events(self, first_day: date, last_day: date) -> list[dict]:
        start, end = day_window(first_day, last_day, self.tz)
        rows = await self.client.appointments(start, end, pages=FIRST_LOAD_PAGES)
        if rows is None:
            raise IncompleteAnswer(f"{self.name} has more appointments from {first_day} to {last_day} than FumiSync "
                                   "reads in one first load")
        return [as_event(row, self.tz) for row in rows]

    # -------------------------------------------------- patients

    async def find_patients(self, *, last_name: str, birth_date: str) -> list[PracticePatient]:
        # Across the whole database, not only this location: a patient seen at another location of
        # the same office is the same person, and must not be added twice.
        rows = await self.client.patients(name=last_name, date_of_birth=birth_date or None)
        if rows is None:
            raise IncompleteAnswer(f"{self.name} found more patients with this last name and birth date than can be read")
        return [_patient(row, self.name) for row in rows if not row.get("inactive")]

    async def create_patient(self, patient: patient_model) -> int:
        """NexHealth needs the patient's email, date of birth and phone number, and a dentist to
        take them in: a CRM contact without them is refused, for a person to complete."""
        missing = [label for label, value in (("email", patient.Email), ("date of birth", patient.Birthdate),
                                              ("phone number", patient.WirelessPhone)) if not str(value or "").strip()]
        if missing:
            needed = " and ".join(missing) if len(missing) < 3 else "email, date of birth and phone number"
            raise RequestRefused(f"{self.name} needs the patient's {needed} to add a new patient",
                                 for_clinic=f"{self.name} needs the patient's {needed} to add a new patient, and the "
                                            f"contact in the CRM has none. Add it to the contact: the booking is tried "
                                            "again.")
        dentist = self._any_dentist()
        bio = {"date_of_birth": str(patient.Birthdate).strip()[:10], "phone_number": patient.WirelessPhone.strip(),
               "cell_phone_number": patient.WirelessPhone.strip()}
        gender = (patient.Gender or "").strip().capitalize()
        if gender in ("Male", "Female", "Other"):
            bio["gender"] = gender
        created = await self.client.create_patient({
            "provider": {"provider_id": dentist},
            "patient": {"first_name": patient.FName.strip(), "last_name": patient.LName.strip(),
                        "email": str(patient.Email).strip(), "bio": bio}})
        return _exact_id(created.get("id"), "the new patient", self.name)

    async def patient(self, patient_id: int) -> PatientDetails | None:
        try:
            row = await self.client.patient(patient_id)
        except NotFound:
            return None
        if exact_id(row.get("id")) != patient_id:
            raise UnexpectedAnswer(f"{self.name} answered a patient read with another patient")
        bio = row.get("bio") if isinstance(row.get("bio"), dict) else {}
        return PatientDetails(patient_id=patient_id, first_name=_text(row.get("first_name")),
                              last_name=_text(row.get("last_name")), birth_date=_day(bio.get("date_of_birth")),
                              mobile_phone=_text(bio.get("cell_phone_number")) or _text(bio.get("phone_number")),
                              email=_text(row.get("email")))

    # -------------------------------------------------- insurance on file (read only)

    async def coverages(self, patient_id: int) -> list[CoverageOnFile]:
        """The patient's active plans, the primary first (the lowest priority). NexHealth answers
        a patient it does not have with 404: no plans, as for one with none.

        The list names each plan by its id and leaves out who holds it. So for a dental plan two
        more things are read: the plan itself (the insurer's name and electronic id), and, when
        the patient is not marked as its holder, the patient's own row on it (the policyholder).
        A plan that is not dental is returned as listed: nobody asks about it."""
        try:
            rows = await self.client.insurance_coverages(patient_id)
        except NotFound:
            return []
        plans: dict[int, dict | None] = {}  # two of a patient's plans may be the same one: read once
        mine = [row for row in rows if exact_id(row.get("patient_id")) == patient_id and row.get("active") is not False]
        coverages = [await self._coverage(row, patient_id, plans) for row in mine]
        return sorted(coverages, key=lambda coverage: coverage.order)

    async def _coverage(self, row: dict, patient_id: int, plans: dict[int, dict | None]) -> CoverageOnFile:
        coverage_id = _exact_id(row.get("id"), "a patient's insurance", self.name)
        priority = row.get("priority")
        relation = _text(row.get("subscription_relation")).lower()
        listed = dict(coverage_id=coverage_id, member_id=_text(row.get("subscriber_num")),
                      order=priority if isinstance(priority, int) and not isinstance(priority, bool) else NO_PRIORITY)
        if _text(row.get("insurance_type")).lower() not in ("", DENTAL):
            own = relation == HOLDS_THE_PLAN
            return CoverageOnFile(medical=True, carrier_id=None, carrier_name="", own_member_id=own,
                                  policyholder_id=patient_id if own else None,
                                  relationship=None if own else RELATIONSHIPS.get(relation, OTHER_RELATIONSHIP), **listed)
        plan = await self._plan(exact_id(row.get("plan_id")), plans) or {}
        name, payer_id = _text(plan.get("name")), _text(plan.get("payer_id"))
        holder = patient_id if relation == HOLDS_THE_PLAN else await self._policyholder(coverage_id)
        own = holder == patient_id  # whatever the relationship says: the patient is the policyholder
        return CoverageOnFile(
            medical=False, carrier_id=insurer_ref(name, payer_id) if name or payer_id else None, carrier_name=name,
            carrier_payer_id=payer_id,
            # The policyholder's id for the plan: NexHealth keeps no separate one for a dependent.
            own_member_id=own, policyholder_id=holder,
            relationship=None if own else RELATIONSHIPS.get(relation, OTHER_RELATIONSHIP),
            group_number=_text(plan.get("group_num")), **listed)

    async def _plan(self, plan_id: int | None, plans: dict[int, dict | None]) -> dict | None:
        """The plan a coverage subscribes to; None when the coverage names none, or it is gone."""
        if plan_id is None:
            return None
        if plan_id not in plans:
            try:
                plan = await self.client.insurance_plan(plan_id)
            except NotFound:
                plan = None
            if plan is not None and exact_id(plan.get("id")) != plan_id:
                raise UnexpectedAnswer(f"{self.name} answered an insurance plan read with another plan")
            plans[plan_id] = plan
        return plans[plan_id]

    async def _policyholder(self, coverage_id: int) -> int | None:
        """Who holds the plan: the patient record of the coverage's subscriber. None when
        NexHealth does not say."""
        try:
            row = await self.client.insurance_coverage(coverage_id)
        except NotFound:
            return None
        if exact_id(row.get("id")) != coverage_id:
            raise UnexpectedAnswer(f"{self.name} answered a patient's plan read with another plan")
        subscriber = row.get("subscriber")
        return exact_id(subscriber.get("id")) if isinstance(subscriber, dict) else None

    # -------------------------------------------------- appointments

    async def broken_kind(self, appointment_id: int, patient_id: int, *, broken_on: date | None) -> str | None:
        """NexHealth says it itself: patient_missed is a no-show, cancelled a cancellation."""
        try:
            visit = read_visit(await self.client.appointment(appointment_id), self.tz)
        except NotFound:
            return None
        return visit.broken_kind

    async def chair_bookings(self, chair: int, day: date) -> list[ChairBooking]:
        """What holds the chair that day: appointments and blocks of time. A cancelled or missed
        appointment no longer does: the dental system takes it off the schedule."""
        start, end = day_window(day, day, self.tz)
        rows = await self.client.appointments(start, end, pages=CHAIR_DAY_PAGES, operatory=chair)
        if rows is None:
            raise IncompleteAnswer(f"{self.name} did not return all of chair {chair} on {day}")
        bookings = []
        for row in rows:
            visit = read_visit(row, self.tz)
            if exact_id(row.get("operatory_id")) != chair or visit.deleted or visit.status == BROKEN:
                continue
            bookings.append(_booking(visit))
        return bookings

    async def patient_bookings(self, patient_id: int) -> list[ChairBooking] | None:
        now = datetime.now(timezone.utc)
        rows = await self.client.appointments(now - PATIENT_PAST, now + PATIENT_FUTURE, pages=PATIENT_PAGES,
                                              patient=patient_id)
        if rows is None:
            return None
        visits = [read_visit(row, self.tz) for row in rows]
        return [_booking(visit) for visit in visits
                if visit.patient_id == patient_id and not visit.deleted and visit.status is not None]

    async def appointment(self, appointment_id: int) -> PracticeAppointment | None:
        try:
            row = await self.client.appointment(appointment_id)
        except NotFound:
            return None  # deleted in the dental system
        visit = read_visit(row, self.tz)
        if visit.appointment_id != appointment_id:
            raise UnexpectedAnswer(f"{self.name} answered an appointment read with another appointment")
        if visit.deleted:
            return None
        if visit.status is None:
            raise UnexpectedAnswer(f"{self.name} answered an appointment read with a block of time")
        return PracticeAppointment(appointment_id=appointment_id, patient_id=visit.patient_id, chair=visit.chair,
                                   start=visit.start, end=visit.end, status=visit.status,
                                   completed=visit.status == COMPLETE, changed_at=visit.changed_at,
                                   read_at=self._now())

    async def create_appointment(self, appointment: NewAppointment) -> int:
        """Book it with the chair's dentist. Only a scheduled appointment that has not started:
        NexHealth books no other status (the core does not ask it to: books_any_status), and drops
        a write whose appointment has started by the time the clinic's server takes it."""
        if appointment.status != SCHEDULED:
            raise RequestRefused(f"{self.name} books only scheduled appointments",
                                 for_clinic=f"{self.name} books only appointments that are on, and the CRM shows this "
                                            f"one as {appointment.status.lower()}, so it was not booked.")
        if appointment.start <= self._now():
            raise RequestRefused(f"{self.name} only takes appointments that have not started yet",
                                 for_clinic=f"{self.name} takes only appointments that have not started yet, so this "
                                            f"one ({appointment.start:%Y-%m-%d %H:%M}) was not booked. Book it in "
                                            f"{self.name} by hand if the visit took place.")
        appt = {"patient_id": appointment.patient_id, "provider_id": self._dentist(appointment.chair),
                "operatory_id": appointment.chair,
                "start_time": _utc(appointment.start, self.tz), "end_time": _utc(appointment.end, self.tz)}
        note = _note(appointment.note)
        if note:
            appt["note"] = note
        created = await self.client.create_appointment(appt)
        return _exact_id(created.get("id"), "the new appointment", self.name)

    async def move_appointment(self, appointment_id: int, *, chair: int, start: datetime, end: datetime,
                               status: str, note: str | None = None) -> None:
        """Its chair and time; Broken cancels it. NexHealth cannot mark a visit complete or a patient
        missed: the office does both itself, so Complete changes only the chair and time."""
        appt: dict = {"operatory_id": chair, "start_time": _utc(start, self.tz), "end_time": _utc(end, self.tz)}
        if status == BROKEN:
            appt["cancelled"] = True
        if note is not None:
            appt["note"] = _note(note)
        await self.client.update_appointment(appointment_id, appt)

    async def replace_note(self, appointment_id: int, note: str) -> None:
        await self.client.update_appointment(appointment_id, {"note": _note(note)})

    async def add_comm_log(self, patient_id: int, text: str) -> None:
        """NexHealth has no communication log to write to: the text is not written (my default,
        2026-12-16). Refusing would fail the booking it came with."""
        logger.info("A comm log was not written: the dental system has none FumiSync can write to",
                    extra={"system": self.name})

    async def add_popup(self, patient_id: int, text: str) -> None:
        await self.client.add_alert(patient_id, text)

    # -------------------------------------------------- helpers

    def _dentist(self, chair: int) -> int:
        dentist = self.chair_dentists.get(chair)
        if dentist is None:
            raise RequestRefused(f"No dentist is chosen for the CRM calendar of chair {chair}",
                                 for_clinic=f"No dentist is chosen for the CRM calendar that books chair {chair}, and "
                                            f"{self.name} books every appointment with one. Choose one under Chairs "
                                            "and dentists on the clinic's settings page: the booking is tried again.")
        return dentist

    def _any_dentist(self) -> int:
        """The dentist a new patient is taken in with: the one most chairs book with."""
        if not self.chair_dentists:
            raise RequestRefused("No dentist is chosen for the clinic's CRM calendars",
                                 for_clinic=f"No dentist is chosen for the clinic's CRM calendars, and {self.name} "
                                            "takes every new patient in with one. Choose one under Chairs and "
                                            "dentists on the clinic's settings page: the booking is tried again.")
        counts: dict[int, int] = {}
        for dentist in self.chair_dentists.values():
            counts[dentist] = counts.get(dentist, 0) + 1
        return max(sorted(counts), key=lambda dentist: counts[dentist])


class DentrixPractice(NexHealthPractice):
    name = "Dentrix"
    provider = "dentrix"


class EaglesoftPractice(NexHealthPractice):
    name = "Eaglesoft"
    provider = "eaglesoft"


class DentrixEnterprisePractice(NexHealthPractice):
    name = "Dentrix Enterprise"
    provider = "dentrix_enterprise"


INSTALLED_SYSTEMS = (DentrixPractice, EaglesoftPractice, DentrixEnterprisePractice)


def insurer_ref(name: str, payer_id: str) -> str:
    """One reference for an insurer across a practice's plans.

    These dental systems keep no record of an insurer apart from its plans: every employer's plan
    repeats the insurer's name and electronic id. The same name under the same id is one
    reference, however it is capitalised or spaced, so a clinic is asked about an insurer once,
    not once for every employer's plan."""
    compared = f"{insurers.same_id(payer_id)}\n{insurers.same_name(name)}"
    return hashlib.sha256(compared.encode()).hexdigest()[:32]


def as_event(row: dict, tz) -> dict:
    """A NexHealth appointment as the line keeps it: the row as it came, and the clinic's
    timezone, so its times can be read on the clinic's wall clock again later (events)."""
    return {"appointment": row, "timezone": getattr(tz, "key", None) or "UTC"}


def _booking(visit: Visit) -> ChairBooking:
    return ChairBooking(appointment_id=visit.appointment_id, patient_id=visit.patient_id, start=visit.start,
                        end=visit.end, entered_at=visit.entered_at, status=visit.status)


def _patient(row: dict, system: str) -> PracticePatient:
    bio = row.get("bio") if isinstance(row.get("bio"), dict) else {}
    return PracticePatient(patient_id=_exact_id(row.get("id"), "a patient", system),
                           first_name=_text(row.get("first_name")), last_name=_text(row.get("last_name")),
                           birth_date=_day(bio.get("date_of_birth")))


def _exact_id(value, what: str, system: str) -> int:
    number = exact_id(value)
    if number is None:
        raise UnexpectedAnswer(f"{system} sent {what} without a readable id")
    return number


def _utc(wall: datetime, tz) -> str:
    return moment(wall, tz).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def _note(note: str | None) -> str:
    return (note or "").strip()[:NOTE_LIMIT]


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _day(value) -> str:
    text = _text(value)[:10]
    try:
        return text if date.fromisoformat(text).year > 1900 else ""
    except ValueError:
        return ""

