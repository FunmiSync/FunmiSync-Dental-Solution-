"""A NexHealth appointment as a PracticeChange: what changed in Dentrix, Eaglesoft or Dentrix Enterprise.

NexHealth does not post these clinics' changes to FumiSync yet: FumiSync reads them
(services.practice_polling) and hands them to the same intake as a webhook's
(practice_webhook_service.accept_practice_changes). So nothing is ever taken as sent by it
(is_sender), and an event is what FumiSync read: {"appointment": NexHealth's row, "timezone": the
clinic's}. The timezone travels with the row, so its times are read on the clinic's wall clock
whenever the line reads it again.
"""
from collections.abc import Mapping
from typing import Any

from app.domain.errors import UnexpectedAnswer
from app.domain.ids import exact_id
from app.integrations.practice.nexhealth.adapter import read_visit
from app.integrations.practice.ports import PracticeAppointment, PracticeChange
from app.services.clinic_time import zone


class NexHealthEvents:
    def __init__(self, name: str):
        self.name = name  # the dental system's provider name: "dentrix", "eaglesoft", "dentrix_enterprise"

    def is_sender(self, *, headers: Mapping[str, str], keys: Mapping[str, str | None]) -> bool:
        return False  # no webhook: its changes are read (practice_polling)

    def read_events(self, *, headers: Mapping[str, str], body: Any) -> list[dict]:
        return []

    def to_change(self, event: dict) -> PracticeChange:
        row = event.get("appointment")
        if not isinstance(row, dict):
            raise UnexpectedAnswer("A dental-system change that is not an appointment")
        if row.get("deleted") is True:  # a deleted appointment needs only its id
            appointment_id = exact_id(row.get("id"))
            if appointment_id is None:
                raise UnexpectedAnswer("The dental system sent a deleted appointment without its id")
            return PracticeChange(appointment_id=appointment_id, deleted=True)
        visit = read_visit(row, zone(event.get("timezone")))
        return PracticeChange(appointment_id=visit.appointment_id, patient_id=visit.patient_id, chair=visit.chair,
                              start=visit.start, end=visit.end, status=visit.status, changed_at=visit.changed_at,
                              entered_at=visit.entered_at, new_patient=visit.new_patient)

    def as_change(self, saved: PracticeChange, now: PracticeAppointment | None) -> PracticeChange:
        if now is None:
            return PracticeChange(appointment_id=saved.appointment_id, deleted=True)
        # When it was entered, and a first visit or not, are kept from the change: a read again
        # answers what the core syncs, not these.
        return PracticeChange(appointment_id=saved.appointment_id, patient_id=now.patient_id, chair=now.chair,
                              start=now.start, end=now.end, status=now.status, changed_at=now.changed_at,
                              entered_at=saved.entered_at, new_patient=saved.new_patient)


def deleted_event(appointment_id: int, tz_name: str | None) -> dict:
    """An appointment the dental system no longer has (NexHealth answered 404 for it), as an event."""
    return {"appointment": {"id": appointment_id, "deleted": True}, "timezone": tz_name}
