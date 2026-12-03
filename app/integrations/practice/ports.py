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
from typing import Protocol, runtime_checkable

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

    async def find_patients(self, *, last_name: str, birth_date: str) -> list[PracticePatient]:
        """Patients with this last name and birth date (the system may match loosely). Raises
        IncompleteAnswer when they cannot all be read: a second identical patient left unseen
        would let the core link the first one."""

    async def create_patient(self, patient: patient_model) -> int:
        """Add the patient; returns the system's patient id."""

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

    async def check_keys(self) -> None:
        """Ask the system something harmless (no patient data) with these keys. Raises
        CredentialsRejected when it refuses them, ProviderUnavailable (or
        CircuitBreakerOpenError) when it cannot answer."""
