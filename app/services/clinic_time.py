"""A clinic's own clock: its local day, its local time, and whether two timezones agree.

Everything is stored in UTC. People think in their clinic's time, so a clinic's "today"
and the times shown to its staff use the timezone it registered with
(registered_clinics.clinic_timezone, an IANA name such as "Africa/Lagos").
"""
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, false, or_

from app.services.errors import InvalidRequest


def zone(name: str | None) -> ZoneInfo | timezone:
    """The clinic's timezone; UTC if it is missing or not a real one (registration rejects those)."""
    try:
        return ZoneInfo(name) if name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def is_timezone(name: str | None) -> bool:
    """Whether the name is a real IANA timezone, such as "Africa/Lagos" or "US/Central"."""
    try:
        return bool(name) and ZoneInfo(name) is not None
    except (ZoneInfoNotFoundError, ValueError):
        return False


def local_today(tz_name: str | None, *, at: datetime | None = None) -> date:
    return (at or datetime.now(timezone.utc)).astimezone(zone(tz_name)).date()


def local_days_in_utc(date_from: date | None, date_to: date | None, tz_name: str | None, *,
                      at: datetime | None = None) -> tuple[datetime, datetime]:
    """From the start of date_from to the end of date_to on the clinic's calendar, in UTC.

    Leave both out for the clinic's "today"; give one for a single day. A day is not always
    24 hours: the day clocks change is 23 or 25, and the bounds follow the clinic's clock."""
    if date_from is None and date_to is None:
        date_from = date_to = local_today(tz_name, at=at)
    date_from = date_from or date_to
    date_to = date_to or date_from
    if date_from > date_to:
        raise InvalidRequest("date_from cannot be after date_to")
    tz = zone(tz_name)
    start = datetime.combine(date_from, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)
    return start, end


def on_local_days(clinic_column, time_column, clinics: Iterable[tuple[UUID, str | None]],
                  date_from: date | None, date_to: date | None, *, at: datetime | None = None):
    """A SQL condition: the row's time falls on those days of its own clinic's calendar.

    Clinics are grouped by timezone, so a DSO with clinics in three timezones gets three
    plain range checks on time_column, which keeps its index usable."""
    by_zone: dict[str | None, list[UUID]] = {}
    for clinic_id, tz_name in clinics:
        by_zone.setdefault(tz_name, []).append(clinic_id)
    conditions = []
    for tz_name, clinic_ids in by_zone.items():
        start, end = local_days_in_utc(date_from, date_to, tz_name, at=at)
        conditions.append(and_(clinic_column.in_(clinic_ids), time_column >= start, time_column < end))
    return or_(*conditions) if conditions else false()


def format_local(value: datetime, tz_name: str | None) -> str:
    """How a moment reads to the clinic's staff, e.g. "01 Dec 09:00 (Africa/Lagos)"."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return f"{value.astimezone(zone(tz_name)):%d %b %H:%M} ({tz_name or 'UTC'})"


# How far ahead two timezones must agree: further ahead than appointments are booked.
AGREE_FOR = timedelta(days=3 * 366)


def same_clock(first: str | None, second: str | None, *, at: datetime | None = None) -> bool:
    """Whether two timezones keep the same time at every moment of the next three years, so
    every booking lands at the same local time. "US/Central" and "America/Chicago" are one
    clock; Jerusalem and Athens are not, though they agree most of the year: Israel changes
    its clocks on a Friday, Europe on the Sunday after.

    Offsets only change when a clock does, so the two are compared now and right after every
    change of either clock. The clocks are read once a day; on a day one changes, the moment
    is found to the second (a clock changes at most once a day). Some 2,000 readings."""
    zones = (zone(first), zone(second))

    def offsets(moment: datetime) -> tuple:
        return tuple(moment.astimezone(tz).utcoffset() for tz in zones)

    moment = at or datetime.now(timezone.utc)
    end = moment + AGREE_FOR
    before = offsets(moment)
    while before[0] == before[1]:
        if moment >= end:
            return True
        following = min(moment + timedelta(days=1), end)
        after = offsets(following)
        for tz, old, new in zip(zones, before, after):
            if old != new:
                changed = offsets(_clock_change(tz, moment, following))
                if changed[0] != changed[1]:
                    return False
        moment, before = following, after
    return False


def _clock_change(tz, start: datetime, end: datetime) -> datetime:
    """The first second after start at which the clock reads a different offset, given that
    it does by end."""
    offset = start.astimezone(tz).utcoffset()
    while end - start > timedelta(seconds=1):
        middle = start + (end - start) / 2
        if middle.astimezone(tz).utcoffset() == offset:
            start = middle
        else:
            end = middle
    return end


# How far a dental system's clock may run from ours and still be read as the clinic's local time
# (or UTC). Wider than any working clock drifts; narrower than the half hour between timezones.
CLOCKS_AGREE = timedelta(minutes=10)


def system_time_in_utc(stamp: datetime | None, system_now: datetime | None, tz_name: str | None, *,
                       now: datetime | None = None) -> datetime | None:
    """When something a dental system stamped on its own clock happened, as a moment on ours (UTC).

    The system stamps wall-clock times without a timezone (OpenDental's DateTStamp), and says
    what its clock read as it answered (system_now). That clock is read as the clinic's local
    time, or else as UTC: whichever puts system_now within CLOCKS_AGREE of our own now. Reading
    it in a timezone, rather than taking the plain difference of the two wall times, keeps a
    daylight-saving change between them from moving the stamp an hour. What is left between the
    two clocks (theirs running a little fast or slow) is taken off the stamp too.

    None when it cannot be told: either time is missing, neither reading agrees with our clock,
    the stamp is later than the system's own now, or the clinic's clock shows the stamp twice
    (the hour clocks go back) or never."""
    if stamp is None or system_now is None:
        return None
    now = now or datetime.now(timezone.utc)
    for tz in (zone(tz_name), timezone.utc):
        their_now = _wall_time_in_utc(system_now, tz)
        if their_now is None or abs(now - their_now) > CLOCKS_AGREE:
            continue
        stamped = _wall_time_in_utc(stamp, tz)
        if stamped is None or stamped > their_now:
            return None
        return stamped + (now - their_now)
    return None


def clinic_moment(wall: datetime, tz_name: str | None) -> datetime:
    """A time on the clinic's wall clock, as a dental system keeps it (2026-12-01 08:00, no
    timezone), as the exact moment it stands for: 2026-12-01T08:00:00+01:00 in Lagos. What a
    CRM is sent, so 08:00 in the dental system shows as 08:00 on the CRM's calendar.

    The offset is the clinic's on that date, not today's: 08:00 in New York is -04:00 in July
    and -05:00 in December. Raises ValueError rather than guess, for a time that already has a
    timezone, a clinic timezone that is missing or not a real one (never read as UTC: every
    time would move), or a time the clinic's clock shows twice or never (the hour it changes)."""
    if wall.tzinfo is not None:
        raise ValueError("A clinic wall-clock time has no timezone of its own")
    if not is_timezone(tz_name):
        raise ValueError(f"{tz_name!r} is not a timezone")
    tz = ZoneInfo(tz_name)
    moment = _wall_time_in_utc(wall, tz)
    if moment is None:
        raise ValueError(f"{wall:%Y-%m-%d %H:%M} is shown twice or never by clocks in {tz_name}")
    return moment.astimezone(tz)


def _wall_time_in_utc(wall: datetime, tz) -> datetime | None:
    """The moment a wall-clock time in tz stands for; None when tz's clock shows it twice or never."""
    first, second = wall.replace(tzinfo=tz, fold=0), wall.replace(tzinfo=tz, fold=1)
    if first.utcoffset() != second.utcoffset():
        return None
    return first.astimezone(timezone.utc)
