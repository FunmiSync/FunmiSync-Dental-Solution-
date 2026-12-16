"""The Overview: how a clinic's bookings turn into visits, seen from both systems at once.

Who sees what (owner, 2026-12-15). A clinic's team sees its own clinic, with the visits worth a
call and the patients' names (security.rbac.require_clinic_access: a DSO role does not open a
clinic). A DSO's team sees totals for the group and for each clinic, never a patient: its numbers
are built from appointment rows alone, and no patient row is read for them.

The words:
- A booking is an appointment row, counted on the clinic's day it was booked (booked_at). Who
  booked it (booked_by): "crm" (marketing), "practice" (the front desk), or not known.
- A visit is an appointment on the clinic's schedule, counted on its own day once its time has
  passed. How it ended:
    showed        Complete;
    no_show       the dental system says missed, or it broke after its time;
    late_cancel   cancelled in the 24 hours before its time;
    cancelled     cancelled earlier, or when FumiSync cannot tell when (it saw the change only
                  later, as in the first load);
    not_marked    still Scheduled after its time: the front desk has not marked it.
- Showed up = showed / (showed + no_show + late_cancel). A cancel under 24 hours is a miss: the
  chair is rarely refilled.
- Chair time freed: the length of no-shows and late cancels. Refilled: the part another visit,
  booked after it broke, took in the same calendar. Lost = freed - refilled.
- Booked while the front desk was closed: at weekends, or before 8 AM or from 6 PM on the
  clinic's clock, until a clinic can set its own opening hours.

Caching (infrastructure.cache.refreshing). Each page is put together from two copies: the slow
numbers, fresh for longer the longer the range, and what must stay current: a clinic's call
list, or whether each of a DSO's clinics is on and what needs attention. Everyone allowed to
see a clinic or DSO gets the same copies; old ones are served at once while one new copy is
made. The numbers are worked out in a thread, so the server goes on answering others.
"""
import asyncio
import hashlib
import json
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from pydantic_core import to_jsonable_python
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.appointment_status import BOOKED_IN_CRM, BOOKED_IN_PRACTICE, BROKEN, COMPLETE, NO_SHOW, SCHEDULED
from app.infrastructure.cache import refreshing
from app.infrastructure.cache.dashboard_cache import clinic_dashboard_scope, dso_dashboard_scope
from app.infrastructure.cache.dso_clinic_page_cache import dso_clinic_list_scope
from app.infrastructure.database import AsyncSessionLocal
from app.integrations.crm.registry import crm_name
from app.integrations.practice.registry import practice_system_name
from app.models.entities import Appointments, Patients, RegisteredClinics
from app.schemas.api import clinic_dashboard_out, dso_dashboard_out
from app.security.encryption import decode_secret
from app.services.booking_rules import DATETIME_FORMAT
from app.services.clinic_time import clinic_moment, zone
from app.services.dso_clinic_page_service import clinic_attention_reason, clinic_status
from app.services.errors import InvalidRequest, NotFound, OperationFailed, ServiceError
from app.services.sync_alerts import open_clinic_alerts

logger = logging.getLogger(__name__)

RANGES = (7, 30, 90, 365)      # the page's 7D, 30D, 90D and 12M
PATTERN_DAYS = 90               # "What FumiSync noticed" reads the last 90 days, whatever the range
LATE_CANCEL = timedelta(hours=24)
MARKED_LATE = timedelta(days=2)  # a break this long after its time was seen late: not a no-show
OPEN_FROM, OPEN_UNTIL = 8, 18   # the front desk's hours, until a clinic can set its own
FAR_AHEAD_DAYS = 21
CALL_LIST_DAYS = 7
CALL_LIST_LIMIT = 50
# How long a copy of a page's numbers stays fresh: longer for longer ranges, which barely move in
# a few minutes. Old copies are still served for a while (refreshing.KEEP_TIMES) while one new
# copy is made.
FRESH_SECONDS = {7: 60, 30: 120, 90: 300, 365: 900}
LIST_FRESH_SECONDS = 60   # a clinic's call list; whether each of a DSO's clinics is on and well
NUMBERS_VERSION = 1       # add one when the numbers are worked out differently in the same shape

SHOWED, NO_SHOW_OUTCOME, LATE_CANCEL_OUTCOME, CANCELLED_OUTCOME, NOT_MARKED, UPCOMING = (
    "showed", "no_show", "late_cancel", "cancelled", "not_marked", "upcoming")
COUNTED = (SHOWED, NO_SHOW_OUTCOME, LATE_CANCEL_OUTCOME)  # what "Showed up" is out of
MISSED = (NO_SHOW_OUTCOME, LATE_CANCEL_OUTCOME)
BAND_STARTS = (10, 12, 14, 16)  # a visit's start hour: before 10, 10-12, 12-2, 2-4, from 4 PM
LEAD_BUCKETS = ((7, "same_week"), (21, "1_2_weeks"), (35, "3_4_weeks"), (None, "5_plus_weeks"))
SOURCES = (BOOKED_IN_CRM, BOOKED_IN_PRACTICE)


@dataclass
class Visit:
    """One appointment row as the dashboard reads it. start and end: the clinic's wall clock."""
    id: UUID
    clinic_id: UUID
    pat_id: UUID
    status: str
    broken_kind: str | None
    booked_by: str | None
    booked_at: datetime | None
    times_moved: int
    new_patient: bool | None
    calendar_id: str
    start: datetime
    end: datetime
    changed_at: datetime
    created_at: datetime

    @property
    def minutes(self) -> int:
        return max(0, int((self.end - self.start).total_seconds() // 60))


@dataclass
class Series:
    """A period's numbers, day by day (index 0 is its first day)."""
    days: int
    booked: dict = field(default_factory=dict)
    showed: list = field(default_factory=list)
    missed: list = field(default_factory=list)
    no_shows: list = field(default_factory=list)
    freed: list = field(default_factory=list)
    refilled: list = field(default_factory=list)

    def __post_init__(self):
        self.booked = {key: [0] * self.days for key in (*SOURCES, "unknown")}
        for name in ("showed", "missed", "no_shows", "freed", "refilled"):
            setattr(self, name, [0] * self.days)

    def bookings(self) -> list[int]:
        return [sum(values) for values in zip(*self.booked.values())]


@dataclass
class Numbers:
    """One clinic's numbers for a period and the one before it, plus its patterns."""
    start: date
    end: date
    current: Series
    previous: Series
    outcomes: dict
    closed: int = 0
    closed_by_crm: int = 0
    heat: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0]))
    lead: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0]))
    first_visits: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0]))
    pattern_visits: int = 0


def check_range(days: int) -> int:
    if days not in RANGES:
        raise InvalidRequest(f"days must be one of {', '.join(str(r) for r in RANGES)}")
    return days


# --------------------------------------------------------------------------- reading the rows

def _wall(text: str | None) -> datetime | None:
    try:
        return datetime.strptime((text or "").strip(), DATETIME_FORMAT)
    except ValueError:
        return None


def _visit(row) -> Visit | None:
    start, end = _wall(row.start_time), _wall(row.end_time)
    if start is None or end is None:
        return None  # a row still being made has no time yet
    return Visit(id=row.id, clinic_id=row.clinic_id, pat_id=row.pat_id, status=row.status,
                 broken_kind=row.broken_kind, booked_by=row.booked_by, booked_at=_aware(row.booked_at),
                 times_moved=row.times_moved or 0, new_patient=row.new_patient, calendar_id=row.calendar_id,
                 start=start, end=end, changed_at=_aware(row.status_changed_at), created_at=_aware(row.created_at))


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


VISIT_COLUMNS = (Appointments.id, Appointments.clinic_id, Appointments.pat_id, Appointments.status,
                 Appointments.broken_kind, Appointments.booked_by, Appointments.booked_at, Appointments.times_moved,
                 Appointments.new_patient, Appointments.calendar_id, Appointments.start_time, Appointments.end_time,
                 Appointments.status_changed_at, Appointments.created_at)


async def _visit_rows(db: AsyncSession, clinic_ids: list[UUID], *, first_day: date, last_day: date,
                      booked_since: datetime | None = None) -> list:
    """The clinics' appointment rows dated first_day..last_day, and every booking made since
    booked_since. Appointment columns only: never a patient's. Read as rows: turning them into
    visits is left to the thread that works out the numbers (_to_visits)."""
    if not clinic_ids:
        return []
    dated = and_(Appointments.date >= first_day.isoformat(), Appointments.date <= last_day.isoformat())
    return (await db.execute(select(*VISIT_COLUMNS).where(
        Appointments.clinic_id.in_(clinic_ids),
        or_(dated, Appointments.booked_at >= booked_since) if booked_since is not None else dated))).all()


def _to_visits(rows) -> list[Visit]:
    return [visit for visit in map(_visit, rows) if visit is not None]


# --------------------------------------------------------------------------- how a visit ended

def _moment(wall: datetime, tz_name: str | None) -> datetime:
    try:
        return clinic_moment(wall, tz_name).astimezone(timezone.utc)
    except ValueError:  # the hour the clock changes, or no timezone: close enough for counting
        return wall.replace(tzinfo=zone(tz_name)).astimezone(timezone.utc)


def outcome(visit: Visit, *, now_wall: datetime, tz_name: str | None) -> str:
    if visit.status == COMPLETE:
        return SHOWED
    if visit.start > now_wall:
        return UPCOMING
    if visit.status == SCHEDULED:
        return NOT_MARKED
    if visit.status != BROKEN:
        return CANCELLED_OUTCOME
    if visit.broken_kind == NO_SHOW:
        return NO_SHOW_OUTCOME
    start = _moment(visit.start, tz_name)
    changed = visit.changed_at
    if visit.broken_kind is None and start <= changed < start + MARKED_LATE:
        return NO_SHOW_OUTCOME  # broken after its time, the dental system not saying why: they did not come
    if start - LATE_CANCEL <= changed < start:
        return LATE_CANCEL_OUTCOME
    return CANCELLED_OUTCOME


def _refilled_minutes(visit: Visit, same_calendar_day: list[Visit]) -> int:
    """How much of a freed visit's time other visits took, booked after it broke. A minute two of
    them share is counted once (review, 2026-12-16: two overlapping visits in the freed hour
    counted its shared half hour twice)."""
    spans = []
    for other in same_calendar_day:
        if other.id == visit.id or other.status == BROKEN:
            continue
        booked = other.booked_at or other.created_at
        if booked is None or booked < visit.changed_at:
            continue
        start, end = max(other.start, visit.start), min(other.end, visit.end)
        if start < end:
            spans.append((start, end))
    taken, reached = timedelta(0), visit.start
    for start, end in sorted(spans):  # by start: each adds only what lies past the ones before
        start = max(start, reached)
        if end > start:
            taken += end - start
            reached = end
    return min(int(taken.total_seconds() // 60), visit.minutes)


def _band(hour: int) -> int:
    return sum(1 for start in BAND_STARTS if hour >= start)


def _lead_bucket(days: int) -> str:
    return next(name for limit, name in LEAD_BUCKETS if limit is None or days < limit)


# --------------------------------------------------------------------------- one clinic's numbers

def clinic_numbers(visits: list[Visit], *, tz_name: str | None, now: datetime, days: int) -> Numbers:
    tz = zone(tz_name)
    now_wall = now.astimezone(tz).replace(tzinfo=None)
    today = now_wall.date()
    start = today - timedelta(days=days - 1)
    previous_start = start - timedelta(days=days)
    pattern_start = today - timedelta(days=PATTERN_DAYS - 1)
    numbers = Numbers(start=start, end=today, current=Series(days), previous=Series(days),
                      outcomes={key: Counter() for key in ("all", *SOURCES)})
    by_calendar_day = defaultdict(list)
    for visit in visits:
        by_calendar_day[(visit.calendar_id, visit.start.date())].append(visit)

    def place(day: date) -> tuple[Series | None, int]:
        if start <= day <= today:
            return numbers.current, (day - start).days
        if previous_start <= day < start:
            return numbers.previous, (day - previous_start).days
        return None, 0

    for visit in visits:
        booked_local = visit.booked_at.astimezone(tz) if visit.booked_at else None
        if booked_local is not None:
            series, index = place(booked_local.date())
            if series is not None:
                series.booked[visit.booked_by if visit.booked_by in SOURCES else "unknown"][index] += 1
                closed = booked_local.weekday() >= 5 or not OPEN_FROM <= booked_local.hour < OPEN_UNTIL
                if series is numbers.current and closed:
                    numbers.closed += 1
                    numbers.closed_by_crm += visit.booked_by == BOOKED_IN_CRM

        ended = outcome(visit, now_wall=now_wall, tz_name=tz_name)
        if ended == UPCOMING:
            continue
        day = visit.start.date()
        series, index = place(day)
        if series is not None:
            if series is numbers.current:
                numbers.outcomes["all"][ended] += 1
                if visit.booked_by in SOURCES:
                    numbers.outcomes[visit.booked_by][ended] += 1
            if ended == SHOWED:
                series.showed[index] += 1
            if ended in MISSED:
                series.missed[index] += 1
                series.freed[index] += visit.minutes
                series.refilled[index] += _refilled_minutes(visit, by_calendar_day[(visit.calendar_id, day)])
            if ended == NO_SHOW_OUTCOME:
                series.no_shows[index] += 1

        if ended in COUNTED and pattern_start <= day <= today:
            missed = ended in MISSED
            numbers.pattern_visits += 1
            cell = numbers.heat[(visit.start.weekday(), _band(visit.start.hour))]
            cell[0] += 1
            cell[1] += missed
            if booked_local is not None and (day - booked_local.date()).days >= 0:
                bucket = numbers.lead[_lead_bucket((day - booked_local.date()).days)]
                bucket[0] += 1
                bucket[1] += missed
            if visit.new_patient is not None and visit.booked_by in SOURCES:
                segment = numbers.first_visits[(visit.new_patient, visit.booked_by)]
                segment[0] += 1
                segment[1] += ended == SHOWED
    return numbers


def _rate(showed: int, out_of: int) -> float | None:
    return round(showed / out_of * 100, 1) if out_of else None


def _source_rate(counts: Counter) -> float | None:
    return _rate(counts[SHOWED], _counted(counts))


def _counted(counts: Counter) -> int:
    """The visits a show rate is worked out from: showed, no-shows and late cancels."""
    return sum(counts[o] for o in COUNTED)


def totals(numbers: Numbers) -> dict:
    current, previous = numbers.current, numbers.previous
    freed, refilled = sum(current.freed), sum(current.refilled)
    return {
        "bookings": sum(current.bookings()), "previous_bookings": sum(previous.bookings()),
        "booked_crm": sum(current.booked[BOOKED_IN_CRM]), "booked_practice": sum(current.booked[BOOKED_IN_PRACTICE]),
        "booked_unknown": sum(current.booked["unknown"]),
        "booked_while_closed": numbers.closed, "booked_while_closed_by_crm": numbers.closed_by_crm,
        "show_rate": _rate(sum(current.showed), sum(current.showed) + sum(current.missed)),
        "previous_show_rate": _rate(sum(previous.showed), sum(previous.showed) + sum(previous.missed)),
        "show_rate_crm": _source_rate(numbers.outcomes[BOOKED_IN_CRM]),
        "show_rate_practice": _source_rate(numbers.outcomes[BOOKED_IN_PRACTICE]),
        "counted": sum(current.showed) + sum(current.missed),
        "counted_crm": _counted(numbers.outcomes[BOOKED_IN_CRM]),
        "counted_practice": _counted(numbers.outcomes[BOOKED_IN_PRACTICE]),
        "no_shows": sum(current.no_shows), "previous_no_shows": sum(previous.no_shows),
        "freed_minutes": freed, "refilled_minutes": refilled, "lost_minutes": freed - refilled,
        "previous_lost_minutes": sum(previous.freed) - sum(previous.refilled),
    }


def daily(numbers_list: list[Numbers], labels: list[date]) -> list[dict]:
    """Day by day, the clinics' numbers added up (each clinic on its own calendar, day i of its
    period), labelled with labels."""
    out = []
    for index, day in enumerate(labels):
        def total(series: str, name: str, key: str | None = None) -> int:
            values = [getattr(getattr(n, series), name) for n in numbers_list]
            return sum((v[key] if key else v)[index] for v in values)
        out.append({
            "date": day,
            "booked_crm": total("current", "booked", BOOKED_IN_CRM),
            "booked_practice": total("current", "booked", BOOKED_IN_PRACTICE),
            "booked_unknown": total("current", "booked", "unknown"),
            "previous_booked": sum(sum(n.previous.booked[key][index] for key in n.previous.booked) for n in numbers_list),
            "showed": total("current", "showed"), "missed": total("current", "missed"),
            "previous_showed": total("previous", "showed"), "previous_missed": total("previous", "missed"),
            "no_shows": total("current", "no_shows"), "previous_no_shows": total("previous", "no_shows"),
            "freed_minutes": total("current", "freed"), "refilled_minutes": total("current", "refilled"),
        })
    return out


def outcomes(numbers_list: list[Numbers], source: str) -> dict:
    counts = sum((n.outcomes[source] for n in numbers_list), Counter())
    return {name: counts[name] for name in (SHOWED, NO_SHOW_OUTCOME, LATE_CANCEL_OUTCOME, CANCELLED_OUTCOME, NOT_MARKED)}


def patterns(numbers_list: list[Numbers]) -> dict:
    heat, lead, first = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    for numbers in numbers_list:
        for target, source in ((heat, numbers.heat), (lead, numbers.lead), (first, numbers.first_visits)):
            for key, (visits, count) in source.items():
                target[key][0] += visits
                target[key][1] += count
    return {
        "days": PATTERN_DAYS,
        "visits": sum(n.pattern_visits for n in numbers_list),
        "heatmap": [{"weekday": weekday, "band": band, "visits": visits, "missed": missed}
                    for (weekday, band), (visits, missed) in sorted(heat.items())],
        "lead_time": [{"bucket": name, "visits": lead[name][0], "missed": lead[name][1]} for _, name in LEAD_BUCKETS],
        "first_visits": [{"new_patient": new, "booked_by": source, "visits": visits, "showed": showed}
                         for (new, source), (visits, showed) in sorted(first.items(), key=lambda item: (not item[0][0], item[0][1]))],
    }


def _window(days: int, today: date) -> tuple[date, date]:
    """Every day the numbers read: the period before this one, and the patterns' 90 days."""
    first = today - timedelta(days=max(2 * days, PATTERN_DAYS) - 1)
    return first, today + timedelta(days=CALL_LIST_DAYS)


# --------------------------------------------------------------------------- the call list

def _reasons(visit: Visit, past: list[tuple[Visit, str]], *, tz) -> list[dict]:
    """Why a visit may be missed, strongest first. past: the patient's earlier visits that count
    (showed or missed), newest first."""
    strong, weak = [], []
    last_three = [ended for _, ended in past[:3]]
    missed = sum(ended in MISSED for ended in last_three)
    if missed >= 2:
        strong.append({"code": "missed_often", "text": f"Missed {missed} of last {len(last_three)}", "strong": True})
    elif last_three and last_three[0] in MISSED:
        strong.append({"code": "missed_last", "text": "Missed last visit", "strong": True})
    if visit.times_moved >= 2:
        reason = {"code": "moved", "text": f"Moved {visit.times_moved} times", "strong": visit.times_moved >= 3}
        (strong if reason["strong"] else weak).append(reason)
    if visit.booked_at is not None:
        ahead = (visit.start.date() - visit.booked_at.astimezone(tz).date()).days
        if ahead >= FAR_AHEAD_DAYS:
            weak.append({"code": "booked_ahead", "text": f"Booked {ahead // 7} weeks ago", "strong": False})
    if visit.new_patient:
        weak.append({"code": "first_visit", "text": "First visit", "strong": False})
    return strong + weak if strong or len(weak) >= 2 else []


async def call_list(db: AsyncSession, clinic: RegisteredClinics, visits: list[Visit], *, now: datetime) -> list[dict]:
    """The coming week's visits that show a warning sign, soonest first: the clinic's own list."""
    tz = zone(clinic.clinic_timezone)
    now_wall = now.astimezone(tz).replace(tzinfo=None)
    today = now_wall.date()
    coming = sorted((v for v in visits if v.status == SCHEDULED and v.start > now_wall
                     and today < v.start.date() <= today + timedelta(days=CALL_LIST_DAYS)), key=lambda v: v.start)
    if not coming:
        return []
    patient_ids = {v.pat_id for v in coming}
    history_rows = (await db.execute(select(*VISIT_COLUMNS).where(
        Appointments.clinic_id == clinic.id, Appointments.pat_id.in_(list(patient_ids)),
        Appointments.date >= (today - timedelta(days=365)).isoformat(),
        Appointments.date <= today.isoformat()))).all()
    history = defaultdict(list)
    for visit in filter(None, map(_visit, history_rows)):
        ended = outcome(visit, now_wall=now_wall, tz_name=clinic.clinic_timezone)
        if ended in COUNTED:
            history[visit.pat_id].append((visit, ended))
    flagged = []
    for visit in coming:
        past = sorted((item for item in history[visit.pat_id] if item[0].start < visit.start),
                      key=lambda item: item[0].start, reverse=True)
        reasons = _reasons(visit, past, tz=tz)
        if reasons:
            flagged.append((visit, reasons))
        if len(flagged) >= CALL_LIST_LIMIT:
            break
    patients = {row.id: row for row in (await db.scalars(select(Patients).where(
        Patients.id.in_(list({visit.pat_id for visit, _ in flagged}))))).all()} if flagged else {}
    out = []
    for visit, reasons in flagged:
        patient = patients.get(visit.pat_id)
        name = " ".join(part for part in (_readable(patient, "FName"), _readable(patient, "LName")) if part)
        out.append({"appointment_id": visit.id, "start": visit.start.strftime("%Y-%m-%dT%H:%M"),
                    "minutes": visit.minutes, "patient_name": name or "Patient",
                    "phone": _readable(patient, "phone") or None, "booked_by": visit.booked_by, "reasons": reasons})
    return out


def _readable(patient: Patients | None, column: str) -> str:
    if patient is None:
        return ""
    try:
        return (decode_secret(getattr(patient, column)) or "").strip()
    except Exception:  # a value that cannot be read is left out, never shown garbled
        return ""


# --------------------------------------------------------------------------- the two pages

def shape_of(numbers_version: int) -> str:
    """Part of every copy's key: copies made by older code (other fields, other sums) are never
    read after a deploy, and need no clearing."""
    schemas = [clinic_dashboard_out.model_json_schema(), dso_dashboard_out.model_json_schema(), numbers_version]
    return hashlib.sha256(json.dumps(schemas, sort_keys=True).encode()).hexdigest()[:12]


SHAPE = shape_of(NUMBERS_VERSION)


async def build_clinic_dashboard(db: AsyncSession, clinic: RegisteredClinics, *, days: int,
                                 now: datetime | None = None) -> clinic_dashboard_out:
    """The clinic's page, built now (uncached)."""
    check_range(days)
    now = now or datetime.now(timezone.utc)
    page = {**await clinic_numbers_part(db, clinic.id, days, now), **await clinic_calls_part(db, clinic.id, now)}
    return clinic_dashboard_out(**page, updated_at=now, refreshing=False)


async def build_clinic_dashboard_cached(db: AsyncSession, clinic: RegisteredClinics, *, days: int) -> dict:
    check_range(days)
    clinic_id = clinic.id
    await db.commit()  # end the access check's read: no connection is held while the copies come
    scope = clinic_dashboard_scope(clinic_id)
    numbers, calls = await asyncio.gather(
        _copy(scope, f"dashboard:clinic:{clinic_id}:{days}:{SHAPE}", FRESH_SECONDS[days], "clinic",
              lambda: _in_own_session(clinic_numbers_part, clinic_id, days)),
        _copy(scope, f"dashboard:clinic:{clinic_id}:calls:{SHAPE}", LIST_FRESH_SECONDS, "clinic",
              lambda: _in_own_session(clinic_calls_part, clinic_id)))
    return _finished({**numbers.value, **calls.value}, numbers, calls)


async def clinic_numbers_part(db: AsyncSession, clinic_id: UUID, days: int, now: datetime | None = None) -> dict:
    """The clinic's page but its call list, JSON-ready."""
    clinic = await _clinic(db, clinic_id)
    now = now or datetime.now(timezone.utc)
    tz_name = clinic.clinic_timezone
    first, last = _window(days, now.astimezone(zone(tz_name)).date())
    since = datetime.combine(first, datetime.min.time(), tzinfo=zone(tz_name))
    rows = await _visit_rows(db, [clinic.id], first_day=first, last_day=last, booked_since=since)
    data_since = await db.scalar(select(func.min(Appointments.date)).where(
        Appointments.clinic_id == clinic.id, Appointments.date != ""))
    about = {"clinic_id": clinic.id, "clinic_name": clinic.clinic_name, "timezone": tz_name,
             "data_since": date.fromisoformat(data_since) if data_since else None,
             "crm_name": crm_name(clinic.crm_type), "practice_name": practice_system_name(clinic)}
    return await asyncio.to_thread(_clinic_numbers_page, rows, about, days, now)


def _clinic_numbers_page(rows, about: dict, days: int, now: datetime) -> dict:
    """In a thread: the clinic's numbers from its rows."""
    numbers = clinic_numbers(_to_visits(rows), tz_name=about["timezone"], now=now, days=days)
    labels = [numbers.start + timedelta(days=i) for i in range(days)]
    return to_jsonable_python({
        **about, "days": days, "start": numbers.start, "end": numbers.end, "totals": totals(numbers),
        "daily": daily([numbers], labels), "outcomes": {key: outcomes([numbers], key) for key in ("all", *SOURCES)},
        "patterns": patterns([numbers])})


async def clinic_calls_part(db: AsyncSession, clinic_id: UUID, now: datetime | None = None) -> dict:
    """The clinic's call list: the same whatever the range, so one copy serves every range."""
    clinic = await _clinic(db, clinic_id)
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(zone(clinic.clinic_timezone)).date()
    rows = await _visit_rows(db, [clinic.id], first_day=today + timedelta(days=1),
                             last_day=today + timedelta(days=CALL_LIST_DAYS))
    return to_jsonable_python({"call_list": await call_list(db, clinic, _to_visits(rows), now=now)})


async def _clinic(db: AsyncSession, clinic_id: UUID) -> RegisteredClinics:
    clinic = await db.get(RegisteredClinics, clinic_id)
    if clinic is None:
        raise NotFound("Clinic not found")
    return clinic


async def build_dso_dashboard(db: AsyncSession, dso_id: UUID, *, days: int,
                              now: datetime | None = None) -> dso_dashboard_out:
    """The group's page, built now (uncached). From appointment and clinic rows alone: never a patient."""
    check_range(days)
    now = now or datetime.now(timezone.utc)
    page = _group_page(await dso_numbers_part(db, dso_id, days, now), await dso_clinic_states_part(db, dso_id, now))
    return dso_dashboard_out(**page, updated_at=now, refreshing=False)


async def build_dso_dashboard_cached(db: AsyncSession, dso_id: UUID, *, days: int) -> dict:
    check_range(days)
    await db.commit()  # end the access check's read: no connection is held while the copies come
    numbers, states = await asyncio.gather(
        _copy(dso_dashboard_scope(dso_id), f"dashboard:dso:{dso_id}:{days}:{SHAPE}", FRESH_SECONDS[days], "group",
              lambda: _in_own_session(dso_numbers_part, dso_id, days)),
        # Kept with the DSO's clinic list: every switch, health change and sync problem drops it.
        _copy(dso_clinic_list_scope(dso_id), f"dashboard:dso:{dso_id}:clinics:{SHAPE}", LIST_FRESH_SECONDS,
              "clinic", lambda: _in_own_session(dso_clinic_states_part, dso_id)))
    return _finished(_group_page(numbers.value, states.value), numbers, states)


async def dso_numbers_part(db: AsyncSession, dso_id: UUID, days: int, now: datetime | None = None) -> dict:
    """The group's numbers and each clinic's, JSON-ready: all but whether each clinic is on and
    what needs attention (dso_clinic_states_part)."""
    now = now or datetime.now(timezone.utc)
    clinics = (await db.execute(
        select(RegisteredClinics.id, RegisteredClinics.clinic_name, RegisteredClinics.clinic_timezone)
        .where(RegisteredClinics.dso_id == dso_id).order_by(RegisteredClinics.clinic_name))).all()
    # The group's days are labelled on the calendar most of its clinics keep.
    common_tz = Counter(c.clinic_timezone for c in clinics).most_common(1)[0][0] if clinics else None
    today = now.astimezone(zone(common_tz)).date()
    first, last = _window(days, today)
    first, last = first - timedelta(days=1), last + timedelta(days=1)  # clinics a timezone either side
    since = datetime.combine(first, datetime.min.time(), tzinfo=timezone.utc)
    rows = await _visit_rows(db, [c.id for c in clinics], first_day=first, last_day=last, booked_since=since)
    return await asyncio.to_thread(_group_numbers_page, dso_id, [tuple(c) for c in clinics], rows, days, now, today)


def _group_numbers_page(dso_id: UUID, clinics: list[tuple], rows, days: int, now: datetime, today: date) -> dict:
    """In a thread: each clinic's numbers on its own calendar, and the group's."""
    by_clinic = defaultdict(list)
    for visit in _to_visits(rows):
        by_clinic[visit.clinic_id].append(visit)
    clinic_rows, all_numbers = [], []
    for clinic_id, name, tz_name in clinics:
        numbers = clinic_numbers(by_clinic[clinic_id], tz_name=tz_name, now=now, days=days)
        all_numbers.append(numbers)
        clinic_rows.append({"clinic_id": clinic_id, "clinic_name": name, "totals": totals(numbers),
                            "daily_bookings": numbers.current.bookings()})
    start = today - timedelta(days=days - 1)
    labels = [start + timedelta(days=i) for i in range(days)]
    return to_jsonable_python({
        "dso_id": dso_id, "days": days, "start": start, "end": today,
        "totals": _group_totals([row["totals"] for row in clinic_rows], all_numbers),
        "daily": daily(all_numbers, labels), "patterns": patterns(all_numbers), "clinics": clinic_rows})


async def dso_clinic_states_part(db: AsyncSession, dso_id: UUID, now: datetime | None = None) -> dict:
    """Whether each of the group's clinics is on, and what needs attention, by clinic id."""
    now = now or datetime.now(timezone.utc)
    clinics = (await db.scalars(select(RegisteredClinics).where(RegisteredClinics.dso_id == dso_id))).all()
    alerts = await open_clinic_alerts(db, [c.id for c in clinics])
    return {"clinics": {str(c.id): {"clinic_name": c.clinic_name, "status": clinic_status(c),
                                    "attention": clinic_attention_reason(c, now, alerts.get(c.id))}
                        for c in clinics}}


def _group_page(numbers: dict, states: dict) -> dict:
    """The group's numbers with each clinic's state now. A clinic its numbers do not have yet
    (added since) shows once they are rebuilt: adding one drops them (registration)."""
    known = states["clinics"]
    clinics = [{**row, **known[str(row["clinic_id"])]} for row in numbers["clinics"] if str(row["clinic_id"]) in known]
    return {**numbers, "clinics": clinics}


def _group_totals(clinic_totals: list[dict], all_numbers: list[Numbers]) -> dict:
    added = {key: sum(t[key] for t in clinic_totals) for key in (
        "bookings", "previous_bookings", "booked_crm", "booked_practice", "booked_unknown", "booked_while_closed",
        "booked_while_closed_by_crm", "no_shows", "previous_no_shows", "freed_minutes", "refilled_minutes",
        "lost_minutes", "previous_lost_minutes", "counted", "counted_crm", "counted_practice")}
    showed = sum(sum(n.current.showed) for n in all_numbers)
    missed = sum(sum(n.current.missed) for n in all_numbers)
    previous_showed = sum(sum(n.previous.showed) for n in all_numbers)
    previous_missed = sum(sum(n.previous.missed) for n in all_numbers)
    by_source = {source: sum((n.outcomes[source] for n in all_numbers), Counter()) for source in SOURCES}
    return {**added, "show_rate": _rate(showed, showed + missed),
            "previous_show_rate": _rate(previous_showed, previous_showed + previous_missed),
            "show_rate_crm": _source_rate(by_source[BOOKED_IN_CRM]),
            "show_rate_practice": _source_rate(by_source[BOOKED_IN_PRACTICE])}


# --------------------------------------------------------------------------- the copies

async def _copy(scope: str, key: str, fresh_seconds: int, line: str, build) -> refreshing.Copy:
    try:
        return await refreshing.copy_of(scope, key, fresh_seconds=fresh_seconds, line=line, build=build)
    except ServiceError:
        raise
    except refreshing.CopyTimedOut:
        raise OperationFailed("The overview is taking longer than usual. Try again in a minute.") from None
    except Exception as exc:  # logged where it was built
        raise OperationFailed("The overview could not be loaded. Try again in a minute.") from exc


def _own_session():
    return AsyncSessionLocal()


async def _in_own_session(part, *args) -> dict:
    """A build runs on its own session: a refresh goes on after the request that started it."""
    async with _own_session() as db:
        return await part(db, *args)


def _finished(page: dict, *copies: refreshing.Copy) -> dict:
    """updated_at: when the oldest of its parts was read. refreshing: a newer copy is being made,
    so the page asks again in a few seconds."""
    return {**page, "updated_at": min(c.built_at for c in copies).isoformat(),
            "refreshing": any(c.refreshing for c in copies)}
