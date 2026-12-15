"""The core's booking rules, the same whichever CRM and dental system a clinic uses.

- appointment_window: turn the CRM's local date and times into a valid booking window.
- chairs_for: which chairs a CRM booking may use, from the clinic's own mapping. It joins
  the CRM side (calendar id, status) to the practice side (chair numbers), so it belongs
  to neither vendor.
- chair_is_free: whether a window clashes with what a chair already holds.
- against_the_system: whether a CRM change may go to an appointment the dental system
  already has, which staff may have changed there since.
- crm_calendar_for, against_the_crm: the same two questions the other way, for a change the
  dental system sends to the CRM.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, cast

import pytz
from dateutil import parser

from app.domain.appointment_status import BROKEN, CANCELLED, NO_SHOW, SCHEDULED
from app.integrations.practice.ports import ChairBooking, PracticeAppointment
from app.models.entities import RegisteredClinics

# How appointment times are stored on our appointments rows.
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
SLOT_MINUTES = 5
MAX_HOURS = 9


def count_move(row: Any, start_text: str) -> None:
    """Count one move on the row (appointments.times_moved, for the dashboard) when its time
    changes to start_text, in DATETIME_FORMAT. Setting a new row's first time is not a move, nor
    is the same time coming back from the other system."""
    if row.start_time and row.start_time.strip() != start_text:
        row.times_moved = (row.times_moved or 0) + 1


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


# ------------------------------------------------------------------ dental system -> CRM

@dataclass(frozen=True)
class CrmSlot:
    """An appointment as the CRM shows it: its calendar, time and status (what a change in the
    dental system sets there). Times are the clinic's wall clock. broken_kind is set only for a
    Broken one, and is NO_SHOW or CANCELLED: the CRM shows "unknown" as cancelled."""
    calendar_ref: str
    start: datetime
    end: datetime
    status: str
    broken_kind: str | None = None

    def __post_init__(self):
        kind = (NO_SHOW if self.broken_kind == NO_SHOW else CANCELLED) if self.status == BROKEN else None
        object.__setattr__(self, "broken_kind", kind)


def chair_calendars(clinic: RegisteredClinics, status: str, chair: int | None) -> list[str]:
    """The CRM calendars mapped to this chair for appointments in this status, each once."""
    calendars: list[str] = []
    for item in _chair_map(clinic).get(status, []):
        if chair is not None and chair in (item.get("operatories") or []) and item.get("calendar_id") not in calendars:
            calendars.append(item.get("calendar_id"))
    return calendars


def crm_calendar_for(clinic: RegisteredClinics, *, status: str, chair: int | None, current: str) -> str | None:
    """The CRM calendar an appointment we already sync belongs on, once the dental system shows it
    in this status and chair; None when the clinic's chair map cannot say (a person decides).

    The chair decides first: a visit moved from an insurance chair to a cash chair moves to the
    cash calendar. A chair not mapped for this status (OpenDental leaves a broken appointment in
    its own chair) keeps the appointment's calendar if that calendar is mapped for the status, or
    moves it to the one calendar that is (a separate "broken" calendar). A status the map does not
    list at all (Complete, usually) keeps the calendar it is on."""
    by_chair = chair_calendars(clinic, status, chair)
    if by_chair:
        if len(by_chair) == 1:
            return by_chair[0]
        return current if current in by_chair else None
    listed = _listed_calendars(clinic, status)
    if not listed or current in listed:
        return current
    return listed[0] if len(listed) == 1 else None


def new_appointment_calendars(clinic: RegisteredClinics, status: str, chair: int | None) -> list[str]:
    """The CRM calendars a dental-system appointment we do not sync yet may go on, whatever its
    status (owner, 2026-12-08: every visit on the schedule is synced). One: it goes there. Several:
    a person decides. None: the chair map does not list its chair, so it stays out of the CRM.

    Its chair under its own status decides first (a separate "broken" chair). Otherwise it goes
    where a scheduled visit in that chair would be, moved as crm_calendar_for moves one when it
    turns to that status, because OpenDental leaves a broken or completed visit in its own chair."""
    by_status = chair_calendars(clinic, status, chair)
    if by_status:
        return by_status
    home = chair_calendars(clinic, SCHEDULED, chair)
    if len(home) != 1:
        return home
    calendar = crm_calendar_for(clinic, status=status, chair=chair, current=home[0])
    return [calendar] if calendar is not None else _listed_calendars(clinic, status)


def _listed_calendars(clinic: RegisteredClinics, status: str) -> list[str]:
    """Every calendar the chair map lists for this status, each once."""
    listed: list[str] = []
    for item in _chair_map(clinic).get(status, []):
        if item.get("calendar_id") not in listed:
            listed.append(item.get("calendar_id"))
    return listed


def against_the_crm(there: CrmSlot, *, wanted: CrmSlot, last_seen: CrmSlot | None,
                    crm_changed_at: datetime | None, change_arrived_at: datetime | None) -> str:
    """Whether a dental-system change may go to an appointment the CRM already has: the mirror of
    against_the_system. The newest change wins, in whichever system it was made.

    there: the appointment as the CRM shows it now. wanted: what the dental system shows.
    last_seen: what the two last agreed on, as kept on our row. crm_changed_at: when anyone last
    changed it in the CRM. change_arrived_at: when the dental system's change reached us, so it
    was made then or a little before. Both UTC; None when not known.

    A CRM that already shows it needs nothing (an echo ends here). A CRM that still shows what
    the two last agreed on was not changed since, so the change goes. Otherwise the CRM was
    changed too: if after this change reached us, the CRM's change is the newer one and stands
    (its own webhook takes it to the dental system); if before, or when it cannot be told, the
    dental system's change goes."""
    if there == wanted:
        return ALREADY_THERE
    if there == last_seen:
        return SEND
    if crm_changed_at is not None and change_arrived_at is not None and crm_changed_at > change_arrived_at:
        return CHANGED_THERE_LATER
    return SEND


def _chair_map(clinic: RegisteredClinics) -> dict[str, list[dict[str, Any]]]:
    raw = clinic.operatory_calendar_map
    return cast(dict[str, list[dict[str, Any]]], raw) if isinstance(raw, dict) else {}
