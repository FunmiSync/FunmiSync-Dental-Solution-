"""What the core needs from any dental (practice management) system, in the core's words.

A dental system's adapter implements PracticeSystem and translates each call into its
vendor's own API: OpenDental's adapter turns chair_bookings into its operatory query, a
booking's length into its 5-minute Pattern, and so on. The core never sees those words.

Times are the clinic's local wall-clock times (naive datetimes). Ids are the system's
own patient and appointment numbers; whole numbers for now, as stored in
patients.pat_num and appointments.AptNum. Failures are raised as the shared kinds in
app.domain.errors (ProviderUnavailable, CredentialsRejected, RequestRefused, IncompleteAnswer,
UnexpectedAnswer). An empty list means nothing was found, and only that: an answer the adapter
cannot read raises UnexpectedAnswer.
"""
from dataclasses import dataclass
from datetime import date, datetime
from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from app.schemas.api import patient_model


@dataclass(frozen=True)
class PracticePatient:
    """A patient the dental system already has."""
    patient_id: int
    first_name: str
    last_name: str
    birth_date: str  # YYYY-MM-DD, "" when the system has none


@dataclass(frozen=True)
class ChairBooking:
    """An appointment already in the system."""
    appointment_id: int
    patient_id: int | None
    start: datetime
    end: datetime
    entered_at: datetime | None = None  # when it was entered in the system; None if the system does not say
    status: str | None = None  # in the words the core sends (NewAppointment.status); None if not given


@dataclass(frozen=True)
class PracticeAppointment:
    """One appointment as the system shows it now: what staff may have changed since we wrote it.

    changed_at and read_at are read on the system's own clock, which may not be ours and whose
    timezone the system may not say: changed_at is when anyone last changed the appointment,
    read_at what that clock showed as it answered. The core places changed_at on its own clock
    from the two (clinic_time.system_time_in_utc). Either is None when the system does not say."""
    appointment_id: int
    patient_id: int | None
    chair: int | None  # None when it is in no chair (an unscheduled list)
    start: datetime
    end: datetime
    status: str        # in the words the core sends (NewAppointment.status)
    completed: bool    # the visit took place: the core never changes it
    changed_at: datetime | None
    read_at: datetime | None
    clinic_number: int | None = None  # the system's clinic, when one database holds several


@dataclass(frozen=True)
class PatientDetails:
    """A patient's details as the dental system keeps them: what a new CRM contact is made of."""
    patient_id: int
    first_name: str
    last_name: str
    birth_date: str   # YYYY-MM-DD, "" when the system has none
    mobile_phone: str  # as staff typed it, "" when there is none
    email: str        # "" when there is none


@dataclass(frozen=True)
class PracticeChange:
    """One appointment the dental system says changed, read from its webhook (PracticeEvents).

    Times are the clinic's wall-clock times, as in PracticeAppointment; changed_at is on the
    system's own clock. status is in the core's words (app.domain.appointment_status), None for a
    row the core does not sync (a planned appointment, a patient note). A deleted appointment
    carries only its id (and its clinic, when the system says)."""
    appointment_id: int
    patient_id: int | None = None
    chair: int | None = None      # None: in no chair
    start: datetime | None = None
    end: datetime | None = None
    status: str | None = None
    clinic_number: int | None = None  # the system's clinic, when one database holds several
    changed_at: datetime | None = None
    deleted: bool = False
    # For the dashboard: when the appointment was entered in the system (its own clock, like
    # changed_at), and whether the system marks it as the patient's first visit. None: not said.
    entered_at: datetime | None = None
    new_patient: bool | None = None


@runtime_checkable
class PracticeEvents(Protocol):
    """A dental system's webhook: who may send it, and what it says, in the core's words."""
    name: str  # as in the webhook URL and the clinic's practice connection, e.g. "opendental"

    def is_sender(self, *, headers: Mapping[str, str], keys: Mapping[str, str | None]) -> bool:
        """Whether the request really comes from the clinic's own system. keys: the clinic's
        saved keys, readable (named as in clinic_connections.CREDENTIAL_NAMES)."""

    def read_events(self, *, headers: Mapping[str, str], body: Any) -> list[dict]:
        """The webhook's changes, one per appointment, each kept as the system sent it (the
        line reads it again with to_change). A row that is not an appointment the core can read
        is left out, not refused: refusing would make the system send the whole batch again."""

    def to_change(self, event: dict) -> PracticeChange:
        """One stored event in the core's words."""

    def as_change(self, saved: PracticeChange, now: PracticeAppointment | None) -> PracticeChange:
        """The saved change's appointment as the system shows it now (PracticeSystem.appointment),
        in the same words as to_change: deleted when the system no longer has it."""


@dataclass(frozen=True)
class FeedState:
    """What the dental system says about sending a clinic's changes to FumiSync's webhook."""
    connected: bool               # it sends every change FumiSync needs, from the computer asked for
    problem: str | None = None    # its own report that sending failed, in its words; None: none
    # Every change made before this moment (a wall-clock time on the system's own clock) has
    # reached FumiSync, by the system's own record of its deliveries. None when it cannot say so
    # for everything it sends: one just set up has delivered nothing yet. Being set up is not
    # having delivered (Codex review, 2026-12-08): a sending that keeps failing is still connected.
    delivered_until: datetime | None = None


@runtime_checkable
class PracticeFeed(Protocol):
    """A dental system that sends its changes to a webhook once told where (OpenDental: its API
    subscriptions). Each call leaves alone whatever other programs asked it to send."""

    async def connect_feed(self, *, url: str, computer: str, start: datetime | None = None) -> FeedState:
        """Make it send every appointment change to url, from that computer: add what is missing,
        correct what differs, remove copies. Safe to call again at any time. What it adds sends
        every change made since start (a wall-clock time on the system's own clock), or from now
        when start is None; what already sends keeps its own place, and reports how far it has
        delivered (FeedState.delivered_until)."""

    async def disconnect_feed(self, *, url: str) -> int:
        """Stop everything it sends to url; how many it stopped."""


# How a patient is related to whoever holds their insurance plan, when that is someone else:
# SPOUSE, CHILD and OTHER_ADULT as insurers know them (app.domain.eligibility), or OTHER for a
# relationship insurers have no word for.
OTHER_RELATIONSHIP = "OTHER"


@dataclass(frozen=True)
class CoverageOnFile:
    """One insurance plan the dental system has on file for a patient."""
    coverage_id: int             # the system's id for this patient on this plan
    order: int                   # the lowest is the primary plan, the next the secondary, ...
    medical: bool                # not a dental plan (a medical or a vision one)
    carrier_id: int | str | None  # the system's reference for the insurer; None: the plan names none
    carrier_name: str            # as the clinic's team typed it
    member_id: str               # the id the insurer knows this coverage by; "" when none is on file
    own_member_id: bool          # member_id is the patient's own, not the policyholder's
    policyholder_id: int | None  # the system's patient id of whoever holds the plan
    relationship: str | None     # None: the patient holds the plan; else SPOUSE, CHILD, OTHER_ADULT or OTHER
    group_number: str = ""
    pending: bool = False        # the clinic's team marked it incomplete or unverified
    # The insurer's electronic id ("" when the clinic entered none), when the system gives it with
    # the plan. None: the system keeps it on the insurer's own record (PracticeCarriers.carrier).
    carrier_payer_id: str | None = None


@dataclass(frozen=True)
class InsuranceCarrier:
    """An insurer as the dental system has it."""
    carrier_id: int | str
    name: str
    payer_id: str  # its electronic id, as entered for the clinic's claims; "" when none


@runtime_checkable
class PracticeInsurance(Protocol):
    """A dental system FumiSync can read a patient's insurance from. Read only: nothing here
    changes the system."""

    async def coverages(self, patient_id: int) -> list[CoverageOnFile]:
        """Every plan on file for the patient, the primary first. [] when none is: the patient
        may pay themselves, or their insurance was not entered yet."""


@runtime_checkable
class PracticeCarriers(Protocol):
    """A dental system that keeps each insurer as a record of its own, apart from the plans: the
    insurer's electronic id is read from there. A system whose plans carry it
    (CoverageOnFile.carrier_payer_id) has none of this."""

    async def carrier(self, carrier_id: int) -> InsuranceCarrier | None:
        """One insurer; None when the system has no such carrier."""


@runtime_checkable
class PracticeVerification(Protocol):
    """A dental system FumiSync can tell that a patient's coverage was verified with the insurer:
    the date its own team reads on the patient's plan. The one thing eligibility writes there."""

    async def mark_verified(self, coverage_id: int, on: date) -> None:
        """Set the day the patient's eligibility on this plan (CoverageOnFile.coverage_id) was
        last verified. Raises RequestRefused when the system no longer has that plan."""


@dataclass(frozen=True)
class NewAppointment:
    patient_id: int
    chair: int
    start: datetime
    end: datetime
    status: str
    note: str | None


@runtime_checkable
class PracticeSystem(Protocol):
    name: str  # how the system is named to clinic staff, e.g. "OpenDental"

    @classmethod
    def for_clinic(cls, clinic: Any, keys: Mapping[str, str | None]) -> "PracticeSystem":
        """The clinic's system, with these keys (named as in clinic_connections.CREDENTIAL_NAMES)."""

    async def find_patients(self, *, last_name: str, birth_date: str) -> list[PracticePatient]:
        """Patients with this last name and birth date (the system may match loosely). Raises
        IncompleteAnswer when they cannot all be read: a second identical patient left unseen
        would let the core link the first one."""

    async def create_patient(self, patient: patient_model) -> int:
        """Add the patient; returns the system's patient id."""

    async def patient(self, patient_id: int) -> PatientDetails | None:
        """The patient's details; None when the system has no such patient."""

    async def broken_kind(self, appointment_id: int, patient_id: int, *, broken_on: date | None) -> str | None:
        """Why a Broken appointment broke, as the system records it: NO_SHOW or CANCELLED
        (app.domain.appointment_status); None when it does not say. broken_on: the day it was
        broken, on the system's clock, when known."""

    async def chair_bookings(self, chair: int, day: date) -> list[ChairBooking]:
        """Everything booked in this chair on this day. Raises IncompleteAnswer when it
        cannot all be read: part of a day would show a taken slot as free."""

    async def patient_bookings(self, patient_id: int) -> list[ChairBooking] | None:
        """All of this patient's appointments, in any chair and on any day; None when they
        could not all be read. Used to look for a booking staff may have moved."""

    async def appointment(self, appointment_id: int) -> PracticeAppointment | None:
        """The appointment as the system shows it now; None when the system no longer has it."""

    async def create_appointment(self, appointment: NewAppointment) -> int:
        """Book it; returns the system's appointment id."""

    async def move_appointment(self, appointment_id: int, *, chair: int, start: datetime, end: datetime,
                               status: str, note: str | None = None) -> None:
        """Set the appointment's chair, time and status; note=None leaves its note as it is."""

    async def replace_note(self, appointment_id: int, note: str) -> None:
        """Replace the appointment's note and change nothing else."""

    async def add_comm_log(self, patient_id: int, text: str) -> None:
        """Add an entry to the patient's communication log."""

    async def add_popup(self, patient_id: int, text: str) -> None:
        """Add a pop-up note staff see when they open the patient."""

    async def scheduled_events(self, first_day: date, last_day: date) -> list[dict]:
        """Every appointment dated from first_day to last_day (both included, on the clinic's
        calendar), as the events its webhook sends (PracticeEvents.to_change reads them): the
        clinic's first load (services.first_load). Raises IncompleteAnswer when they cannot all
        be read."""

    async def check_keys(self) -> None:
        """Ask the system something harmless (no patient data) with these keys. Raises
        CredentialsRejected when it refuses them, ProviderUnavailable (or
        CircuitBreakerOpenError) when it cannot answer."""
