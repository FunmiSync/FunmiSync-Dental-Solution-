"""The core's booking rules, the same whichever CRM and dental system a clinic uses.

- appointment_window: turn the CRM's local date and times into a valid booking window.
- chairs_for: which chairs a CRM booking may use, from the clinic's own mapping. It joins
  the CRM side (calendar id, status) to the practice side (chair numbers), so it belongs
  to neither vendor.
- chair_is_free: whether a window clashes with what a chair already holds.
- against_the_system: whether a CRM change may go to an appointment the dental system
  already has, which staff may have changed there since.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, cast

import pytz
from dateutil import parser

from app.integrations.practice.ports import ChairBooking, PracticeAppointment
from app.models.entities import RegisteredClinics

# How appointment times are stored on our appointments rows.
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
SLOT_MINUTES = 5
MAX_HOURS = 9


def appointment_window(date_str: str, start_time: str, end_time: str, clinic_timezone: str) -> tuple[datetime, datetime]:
    """The booking's start and end as the clinic's local wall-clock times (naive).

    Raises ValueError for a window that is not positive, not in 5-minute steps, longer than
    nine hours, given with an offset, or crossing a daylight-saving change; pytz raises for
    a local time that does not exist (the hour skipped when clocks go forward)."""
    start_dt = parser.parse(f"{date_str} {start_time}")
    end_dt = parser.parse(f"{date_str} {end_time}")
    if start_dt.tzinfo is not None or end_dt.tzinfo is not None:
        raise ValueError("Appointment times must be local times without an offset")
    tz = pytz.timezone(clinic_timezone)
    start_dt = tz.localize(start_dt, is_dst=None)
    end_dt = tz.localize(end_dt, is_dst=None)
    if start_dt.utcoffset() != end_dt.utcoffset():
        raise ValueError("Appointment cannot span a daylight-saving time change")
    seconds = (end_dt - start_dt).total_seconds()
    if seconds <= 0 or seconds > MAX_HOURS * 60 * 60 or seconds % (SLOT_MINUTES * 60):
        raise ValueError("Appointment duration must be positive, in five-minute increments, and at most nine hours")
    return start_dt.replace(tzinfo=None), end_dt.replace(tzinfo=None)


def chair_is_free(bookings: Iterable[ChairBooking], start: datetime, end: datetime, *,
                  ignore_appointment_id: int | None = None) -> bool:
    """True when nothing in the chair overlaps start-end (the appointment being moved is ignored)."""
    for booking in bookings:
        if ignore_appointment_id is not None and str(booking.appointment_id) == str(ignore_appointment_id):
            continue
        if start < booking.end and end > booking.start:
            return False
    return True


def chairs_for(clinic: RegisteredClinics, status: str, calendar_id: str) -> list[int]:
    """The chairs mapped to this CRM calendar for appointments in this status; [] when none."""
    raw_mapping = clinic.operatory_calendar_map
    if not isinstance(raw_mapping, dict):
        return []
    mapping = cast(dict[str, list[dict[str, Any]]], raw_mapping)
    chairs: list[int] = []
    for item in mapping.get(status, []):
        if item.get("calendar_id") == calendar_id:
            chairs.extend(item.get("operatories", []))
    return chairs


@dataclass(frozen=True)
class Slot:
    """An appointment's time and status: what a CRM change sets, and what staff may change."""
    start: datetime
    end: datetime
    status: str


# Two changes this close cannot be put in order: a CRM change reaches us a moment after it is
# made, and the dental system's clock is read to the second.
SAME_MOMENT = timedelta(minutes=2)

# What becomes of a CRM change to an appointment the dental system already has:
ALREADY_THERE = "already_there"                  # the system already shows it: nothing to send
SEND = "send"                                    # nobody changed it since we did, or the CRM's change is newer
COMPLETED = "completed"                          # the visit took place: never changed
CHANGED_THERE_LATER = "changed_there_later"      # staff changed it after the CRM change arrived: theirs stands
CHANGED_THERE_UNCLEAR = "changed_there_unclear"  # staff changed it, and which came last cannot be told


def against_the_system(there: PracticeAppointment, *, wanted: Slot, last_sent: Slot | None, chairs: list[int] | None,
                       crm_changed_at: datetime | None, there_changed_at: datetime | None) -> str:
    """Whether a CRM change may go to an appointment the dental system already has. The newest
    change wins, in whichever system it was made.

    there: the appointment as the system shows it now. wanted: what the CRM change asks for.
    last_sent: what we last wrote there. chairs: when the CRM change moves the appointment to
    another calendar, the chairs mapped to it; None when any chair will do, as staff chose it.
    crm_changed_at: when the CRM change reached us. there_changed_at: when anyone last changed
    the appointment there. Both are UTC on our clock; None when not known.

    A change the system already shows needs nothing sent, whoever made it: this is also what
    ends an echo, a change of ours that comes back. A completed visit is never changed.
    Otherwise, if the system still shows what we last wrote, nobody else changed its time or
    status, so the CRM's change goes. If it shows something else, staff changed it, and the
    later of their change and the CRM's stands; when the two cannot be put in order, a person
    decides."""
    now_there = Slot(there.start, there.end, there.status)
    if now_there == wanted and (chairs is None or there.chair in chairs):
        return ALREADY_THERE
    if there.completed:
        return COMPLETED
    if now_there == last_sent:
        return SEND
    if crm_changed_at is None or there_changed_at is None:
        return CHANGED_THERE_UNCLEAR
    if there_changed_at > crm_changed_at + SAME_MOMENT:
        return CHANGED_THERE_LATER
    if there_changed_at < crm_changed_at - SAME_MOMENT:
        return SEND
    return CHANGED_THERE_UNCLEAR
