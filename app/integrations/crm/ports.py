"""What the core needs from any CRM, in the core's words.

The CRM's name in the webhook URL (/webhook/<name>/<clinic id>) picks its adapter. The
adapter does what differs from CRM to CRM: it checks that the request really comes from
the clinic's account (a secret header, a signed body...), reads the CRM's own payload,
and turns each event into an AppointmentChange. Events are stored as the CRM sent them
(inbound_events.payload); the worker asks the same adapter to translate them when their
turn comes, so events queued before a change of code are still understood.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Protocol, runtime_checkable


@dataclass(frozen=True)
class AppointmentChange:
    """One change to one CRM appointment."""
    appointment_ref: str   # the CRM's own id for the appointment (stored as event_id)
    contact_ref: str       # the CRM's own id for the person
    first_name: str
    last_name: str
    birth_date: str | None
    gender: str | None
    phone: str | None
    email: str | None
    address: str | None
    date: str              # the clinic's local date, YYYY-MM-DD
    start_time: str        # local, HH:MM
    end_time: str
    status: str
    calendar_ref: str      # the CRM calendar; the clinic's chair mapping is keyed by it
    note: str              # the appointment's note ("" when there is none)
    comm_log: str
    popup: str
    broken_kind: str | None = None  # NO_SHOW or CANCELLED for a BROKEN one, when the CRM's word says

    @property
    def patient_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


@dataclass(frozen=True)
class CrmContact:
    """A person the CRM already has."""
    contact_ref: str
    first_name: str
    last_name: str
    birth_date: str | None = None  # YYYY-MM-DD; None when the CRM has none (or none it can read)


@dataclass(frozen=True)
class NewContact:
    """A person to add to the CRM, from the dental system's patient."""
    first_name: str
    last_name: str
    phone: str              # E.164 (app.domain.phone)
    email: str | None
    birth_date: str | None  # YYYY-MM-DD


@dataclass(frozen=True)
class CrmBooking:
    """What the core writes to a CRM appointment. start and end are exact moments with their
    offset (clinic_time.clinic_moment), so the CRM shows the dental system's 08:00 as 08:00."""
    calendar_ref: str
    start: datetime
    end: datetime
    status: str                     # app.domain.appointment_status
    broken_kind: str | None = None  # NO_SHOW or CANCELLED for a BROKEN one, when known


@dataclass(frozen=True)
class CrmAppointment:
    """A CRM appointment as the CRM shows it now. start, end and changed_at are exact moments
    (with their offset); status is in the core's words, "" when the CRM's word has none."""
    appointment_ref: str
    contact_ref: str | None
    calendar_ref: str
    start: datetime
    end: datetime
    status: str
    broken_kind: str | None
    changed_at: datetime | None   # when anyone last changed it; None when the CRM does not say
    deleted: bool = False
    added_at: datetime | None = None  # when it was added to the CRM; None when the CRM does not say


@runtime_checkable
class CrmAccount(Protocol):
    """One clinic's CRM account, with its keys: what the core reads and writes there when it
    copies the dental system's changes to the CRM. Failures are raised as app.domain.errors."""

    async def find_contacts(self, *, last_name: str, phone: str) -> list[CrmContact]:
        """Contacts with this last name (any case) and this phone (E.164)."""

    async def create_contact(self, contact: NewContact) -> str:
        """Add the person; returns the CRM's contact id."""

    async def appointment(self, appointment_ref: str) -> CrmAppointment | None:
        """The appointment as the CRM shows it now; None when the CRM no longer has it."""

    async def contact_appointments(self, contact_ref: str) -> list[CrmAppointment]:
        """Every appointment the contact has."""

    async def create_appointment(self, contact_ref: str, booking: CrmBooking, *, notify: bool) -> str:
        """Book it; returns the CRM's appointment id. notify: let the CRM's automations
        (reminders, confirmations) run for it."""

    async def update_appointment(self, appointment_ref: str, booking: CrmBooking, *, notify: bool) -> None:
        """Set the appointment's calendar, time and status."""


@runtime_checkable
class CrmAdapter(Protocol):
    name: str           # as it appears in the webhook URL, e.g. "ghl"
    display_name: str   # how the CRM is named to people, e.g. "GoHighLevel"

    def check_sender(self, *, headers: Mapping[str, str], body: bytes, stored_secret: str | None) -> None:
        """Raise unless the request really comes from this clinic's CRM account. stored_secret:
        the clinic's webhook secret as saved (encrypted); None when it has none. Only the
        current secret works: a rotation stops the old one at once."""

    def read_events(self, body: Any) -> list[dict]:
        """The webhook's events, validated, each in the CRM's own shape. Raises
        pydantic.ValidationError for a payload the CRM would not send."""

    def to_change(self, event: dict) -> AppointmentChange:
        """One stored event in the core's words."""

    async def calendar_account(self, *, api_key: str, account_ref: str, calendar_ref: str) -> str | None:
        """The account (GoHighLevel: location) the calendar belongs to, or None when the reply
        does not say. Raises NotFound when the CRM has no such calendar, other
        app.domain.errors (or CircuitBreakerOpenError) when it cannot be asked."""

    async def calendars(self, *, api_key: str, account_ref: str) -> list[tuple[str, str]] | None:
        """The account's calendars as (id, name), for the settings page to offer by name; None
        when the reply does not list them (the page then asks for the id). Raises
        app.domain.errors (or CircuitBreakerOpenError) when the CRM cannot be asked."""

    async def account_timezone(self, *, api_key: str, account_ref: str) -> str | None:
        """The timezone the clinic's CRM account keeps appointment times in, or None when its
        reply does not say. Raises app.domain.errors (or CircuitBreakerOpenError) when the
        CRM cannot be asked."""

    def account(self, *, api_key: str, account_ref: str, timezone: str) -> CrmAccount:
        """The clinic's account, to read and write in. timezone: the clinic's, which the CRM
        account keeps too (the clinic's line checks it), for any time the CRM sends without
        an offset. No I/O happens here."""
