"""One clinic's GoHighLevel location as a CrmAccount: contacts and appointments in the core's words.

GoHighLevel keeps exact moments ("2026-12-01T08:00:00-05:00") and shows them on the location's
clock; the clinic's line checks that clock is the clinic's. Statuses are translated in
statuses.py. A reply without a field the core reads is refused (UnexpectedAnswer), never read
as "nothing there": a contact that exists would be added again.
"""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.domain.errors import NotFound, UnexpectedAnswer
from app.integrations.crm.ghl.client import GHL
from app.integrations.crm.ghl.schemas import create_appointment_ghl, create_contact_ghl, update_appointment_ghl
from app.integrations.crm.ghl.statuses import from_core, to_core
from app.integrations.crm.ports import CrmAppointment, CrmBooking, CrmContact, NewContact


class GhlAccount:
    def __init__(self, client: GHL, *, timezone: str):
        self.client = client
        self.location_id = client.location_id
        self.timezone = timezone

    async def find_contacts(self, *, last_name: str, phone: str) -> list[CrmContact]:
        reply = await self.client.search_contacts(last_name=last_name, phone=phone)
        contacts = reply.get("contacts") if isinstance(reply, dict) else None
        if not isinstance(contacts, list) or not all(isinstance(row, dict) for row in contacts):
            raise UnexpectedAnswer("GoHighLevel answered a contact search without a list of contacts")
        return [CrmContact(contact_ref=_required(row, "id", "a contact"), first_name=str(row.get("firstName") or ""),
                           last_name=str(row.get("lastName") or ""), birth_date=_birth_date(row.get("dateOfBirth")))
                for row in contacts]

    async def create_contact(self, contact: NewContact) -> str:
        body = create_contact_ghl(firstName=contact.first_name, lastName=contact.last_name, phone=contact.phone,
                                  email=contact.email or None, dateOfBirth=contact.birth_date or None)
        reply = await self.client.create_contact(body)
        created = reply.get("contact") if isinstance(reply, dict) else None
        return _required(created if isinstance(created, dict) else {}, "id", "the new contact")

    async def appointment(self, appointment_ref: str) -> CrmAppointment | None:
        try:
            reply = await self.client.get_appointment(appointment_ref)
        except NotFound:
            return None  # deleted in GoHighLevel
        event = reply.get("event") if isinstance(reply, dict) else None
        if not isinstance(event, dict):
            raise UnexpectedAnswer("GoHighLevel answered an appointment read without the appointment")
        appointment = self._appointment(event)
        if appointment.appointment_ref != appointment_ref:
            raise UnexpectedAnswer("GoHighLevel answered an appointment read with another appointment")
        return appointment

    async def contact_appointments(self, contact_ref: str) -> list[CrmAppointment]:
        reply = await self.client.get_contact_appointments(contact_ref)
        events = reply.get("events") if isinstance(reply, dict) else None
        if not isinstance(events, list) or not all(isinstance(row, dict) for row in events):
            raise UnexpectedAnswer("GoHighLevel answered a contact's appointments without a list")
        return [self._appointment(row) for row in events]

    async def create_appointment(self, contact_ref: str, booking: CrmBooking, *, notify: bool) -> str:
        body = create_appointment_ghl(
            calendarId=booking.calendar_ref, locationId=self.location_id, contactId=contact_ref,
            startTime=booking.start, endTime=booking.end, ignoreFreeSlotValidation=True,
            appointmentStatus=from_core(booking.status, booking.broken_kind), toNotify=notify)
        reply = await self.client.create_appointments(body)
        # The reply is the appointment itself ({"id": ..., "calendarId": ...}).
        return _required(reply if isinstance(reply, dict) else {}, "id", "the new appointment")

    async def update_appointment(self, appointment_ref: str, booking: CrmBooking, *, notify: bool) -> None:
        # ignoreFreeSlotValidation: the dental system already holds the visit at that time, so
        # GoHighLevel's own free-slot rules must not refuse it.
        body = update_appointment_ghl(
            calendarId=booking.calendar_ref, startTime=booking.start, endTime=booking.end,
            ignoreFreeSlotValidation=True, appointmentStatus=from_core(booking.status, booking.broken_kind),
            toNotify=notify)
        await self.client.update_appointments(body, appointment_ref)

    def _appointment(self, row: dict) -> CrmAppointment:
        status, broken_kind = to_core(row.get("appointmentStatus") or row.get("status"))
        contact = row.get("contactId")
        return CrmAppointment(
            appointment_ref=_required(row, "id", "an appointment"),
            contact_ref=contact if isinstance(contact, str) and contact else None,
            calendar_ref=str(row.get("calendarId") or ""),
            start=self._moment(row.get("startTime"), "startTime"), end=self._moment(row.get("endTime"), "endTime"),
            status=status, broken_kind=broken_kind,
            changed_at=self._moment(row.get("dateUpdated"), "dateUpdated", required=False),
            deleted=row.get("deleted") is True,
            added_at=self._moment(row.get("dateAdded"), "dateAdded", required=False))

    def _moment(self, value, field: str, *, required: bool = True) -> datetime | None:
        """An exact moment. GoHighLevel writes one with its offset (or "Z"); one without is on the
        location's clock, which is the clinic's."""
        try:
            moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            if not required:
                return None
            raise UnexpectedAnswer(f"GoHighLevel sent an appointment without a readable {field}") from None
        return moment if moment.tzinfo is not None else moment.replace(tzinfo=ZoneInfo(self.timezone))


def _required(row: dict, field: str, what: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise UnexpectedAnswer(f"GoHighLevel sent {what} without its {field}")
    return value.strip()


def _birth_date(value) -> str | None:
    """A contact's dateOfBirth as YYYY-MM-DD: its date part ("1990-01-01" or "1990-01-01T00:00:00.000Z").
    None when it has none, or one that is not a real date: it is then simply not compared."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError:
        return None
