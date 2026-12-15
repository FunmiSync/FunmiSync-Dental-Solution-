"""OpenDental's webhook ("API Events") as PracticeEvents: who sent it, and what changed.

A clinic's OpenDental sends what its subscriptions watch (https://www.opendental.com/site/apievents.html):
- Authorization: the clinic's customer key, as it is (no prefix). It is how we know the sender.
- Event-Type: "WatchTable: Appointment" or "WatchTable: AppointmentDeleted" (OpenDental 22.4.35+;
  without it, the rows are appointments).
- The body: a list of whole rows changed since its last poll, up to 1000 at a time, with no
  "new" or "changed" label. A row comes once per change, including changes we made ourselves.
"""
import hmac
import logging
from collections.abc import Mapping
from typing import Any

from app.domain.appointment_status import BROKEN, COMPLETE, SCHEDULED
from app.domain.errors import UnexpectedAnswer
from app.domain.ids import exact_id
from app.integrations.practice.opendental.adapter import WATCHED_TABLES, _booking, _local_time
from app.integrations.practice.ports import PracticeAppointment, PracticeChange

logger = logging.getLogger(__name__)

APPOINTMENT, APPOINTMENT_DELETED = WATCHED_TABLES  # the tables FumiSync's subscriptions watch

# OpenDental's AptStatus in the core's words. UnschedList: broken and moved to the Unscheduled
# List. ASAP: an older OpenDental's scheduled appointment the patient wants sooner. Planned,
# PtNote and PtNoteCompleted are not visits on the schedule: not synced (None).
_STATUSES = {"Scheduled": SCHEDULED, "ASAP": SCHEDULED, "Complete": COMPLETE, "Broken": BROKEN,
             "UnschedList": BROKEN}


class OpenDentalEvents:
    name = "opendental"

    def is_sender(self, *, headers: Mapping[str, str], keys: Mapping[str, str | None]) -> bool:
        sent = (_header(headers, "Authorization") or "").strip()
        expected = (keys.get("customer_key") or "").strip()
        # Compared in constant time, so the answer's timing gives nothing of the key away.
        return bool(sent and expected) and hmac.compare_digest(sent.encode(), expected.encode())

    def read_events(self, *, headers: Mapping[str, str], body: Any) -> list[dict]:
        table = _watched_table(headers)
        if table not in (APPOINTMENT, APPOINTMENT_DELETED):
            return []  # a table FumiSync does not watch
        rows = body if isinstance(body, list) else [body] if isinstance(body, dict) else []
        events = []
        for row in rows:
            event = {"table": table, "row": row}
            try:
                self.to_change(event)
            except (UnexpectedAnswer, TypeError, ValueError) as exc:
                logger.warning("OpenDental sent a row FumiSync cannot read; it is left out", extra={"reason": str(exc)})
                continue
            events.append(event)
        return events

    def to_change(self, event: dict) -> PracticeChange:
        row = event.get("row")
        if not isinstance(row, dict):
            raise UnexpectedAnswer("OpenDental sent a row that is not a record")
        clinic_number = exact_id(row.get("ClinicNum"))  # 0 (no clinic) reads as None: not said
        if event.get("table") == APPOINTMENT_DELETED:
            # Not documented: read the AptNum, or the deleted object's number.
            appointment_id = exact_id(row.get("AptNum")) or exact_id(row.get("ObjectNum"))
            if appointment_id is None:
                raise UnexpectedAnswer("OpenDental sent a deleted appointment without its AptNum")
            return PracticeChange(appointment_id=appointment_id, clinic_number=clinic_number, deleted=True)
        booking = _booking(row)
        return _change(booking.appointment_id, patient_id=booking.patient_id,
                       chair=exact_id(row.get("Op")),  # 0: in no chair
                       start=booking.start, end=booking.end, status=booking.status, clinic_number=clinic_number,
                       changed_at=_local_time(row.get("DateTStamp")), entered_at=booking.entered_at,
                       new_patient=_yes_no(row.get("IsNewPatient")))

    def as_change(self, saved: PracticeChange, now: PracticeAppointment | None) -> PracticeChange:
        if now is None:
            return PracticeChange(appointment_id=saved.appointment_id, clinic_number=saved.clinic_number, deleted=True)
        # The clinic it is in now: moved to another clinic of the database, it left this one's
        # schedule (crm_appointment_service.seen_by). Not said: the one it was sent for.
        clinic_number = now.clinic_number if now.clinic_number is not None else saved.clinic_number
        # When it was entered, and a first visit or not, are kept from the change: a read again
        # answers what the core syncs, not these.
        return _change(saved.appointment_id, patient_id=now.patient_id, chair=now.chair, start=now.start, end=now.end,
                       status=now.status, clinic_number=clinic_number, changed_at=now.changed_at,
                       entered_at=saved.entered_at, new_patient=saved.new_patient)


def _change(appointment_id: int, *, patient_id, chair, start, end, status: str | None, clinic_number,
            changed_at, entered_at=None, new_patient: bool | None = None) -> PracticeChange:
    """An appointment row in the core's words, from the webhook or read again."""
    # A broken appointment sent to the Unscheduled List may keep no date (0001-01-01).
    on_schedule = start.year > 1900
    return PracticeChange(appointment_id=appointment_id, patient_id=patient_id, chair=chair,
                          start=start if on_schedule else None, end=end if on_schedule else None,
                          status=_STATUSES.get(status or ""), clinic_number=clinic_number, changed_at=changed_at,
                          entered_at=entered_at, new_patient=new_patient)


def _yes_no(value) -> bool | None:
    """OpenDental's "true"/"false" (IsNewPatient), as a bool; None when it says neither."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    return True if text == "true" else False if text == "false" else None


def _header(headers: Mapping[str, str], name: str) -> str | None:
    # Any case: HTTP header names are not case sensitive.
    return next((value for key, value in headers.items() if key.lower() == name.lower()), None)


def _watched_table(headers: Mapping[str, str]) -> str:
    """The table from Event-Type ("WatchTable: Appointment"); "" for an event that watches no
    table (a UI event). An OpenDental too old to send the header can only be sending appointments."""
    event_type = _header(headers, "Event-Type")
    if event_type is None:
        return APPOINTMENT
    kind, _, table = event_type.partition(":")
    return table.strip() if kind.strip().lower() == "watchtable" else ""
