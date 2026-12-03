"""What the core needs from any CRM, in the core's words.

The CRM's name in the webhook URL (/webhook/<name>/<clinic id>) picks its adapter. The
adapter does what differs from CRM to CRM: it checks that the request really comes from
the clinic's account (a secret header, a signed body...), reads the CRM's own payload,
and turns each event into an AppointmentChange. Events are stored as the CRM sent them
(inbound_events.payload); the worker asks the same adapter to translate them when their
turn comes, so events queued before a change of code are still understood.
"""
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable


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

    @property
    def patient_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


@runtime_checkable
class CrmAdapter(Protocol):
    name: str           # as it appears in the webhook URL, e.g. "ghl"
    display_name: str   # how the CRM is named to people, e.g. "GoHighLevel"

    def check_sender(self, *, headers: Mapping[str, str], body: bytes, secrets: Sequence[str | None]) -> int:
        """Which of the clinic's webhook secrets proves the request comes from its CRM account:
        0 the current one, 1 the previous one (still working after a rotation). Raise unless
        one does. secrets: readable, current first; the core decides which still work."""

    def read_events(self, body: Any) -> list[dict]:
        """The webhook's events, validated, each in the CRM's own shape. Raises
        pydantic.ValidationError for a payload the CRM would not send."""

    def to_change(self, event: dict) -> AppointmentChange:
        """One stored event in the core's words."""

    async def calendar_account(self, *, api_key: str, account_ref: str, calendar_ref: str) -> str | None:
        """The account (GoHighLevel: location) the calendar belongs to, or None when the reply
        does not say. Raises NotFound when the CRM has no such calendar, other
        app.domain.errors (or CircuitBreakerOpenError) when it cannot be asked."""

    async def account_timezone(self, *, api_key: str, account_ref: str) -> str | None:
        """The timezone the clinic's CRM account keeps appointment times in, or None when its
        reply does not say. Raises app.domain.errors (or CircuitBreakerOpenError) when the
        CRM cannot be asked."""
