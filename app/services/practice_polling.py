"""The changes of a dental system FumiSync reaches through a program on the clinic's server (Dentrix,
Eaglesoft and Dentrix Enterprise, through NexHealth; owner 2026-12-16): the safety net under
NexHealth's webhook.

The changes come by webhook (installed_webhooks, owner 2026-12-16). NexHealth stops sending to an
address that keeps failing and drops what it could not deliver, so every 30 minutes (READ_EVERY)
each such clinic whose first load is finished is also asked for the appointments changed since it
was last asked (updated_since). They go to the same intake as the webhook's
(practice_webhook_service.accept_practice_changes): a change the webhook already brought is
dropped there as nothing to do. It does not look at the bookings and changes FumiSync sent: what
became of them is NexHealth's word alone, by webhook (owner, 2026-12-16; practice_writes).

The program itself reads the dental system every 10 to 15 minutes, by NexHealth's docs: a change
made at the front desk reaches the CRM within about 15 minutes by webhook.

- From where: changes_owed_from. The first load sets it to when it read the appointments, and each
  read that works moves it to when that read began. A read that fails leaves it, so the next read
  asks from the same place and nothing is missed. Each read asks READ_OVERLAP earlier: NexHealth's
  clock and ours may differ, and a change read twice is dropped as nothing to do.
- Switched back on within 30 days (clinic_switch_on): from the switch-off (changes_resend_from),
  which the first read that works clears. A switched-off clinic is not read.
- A deleted appointment is not in those reads: it is gone. So once an hour each clinic's coming
  60 days are read whole (_look_whole). An appointment FumiSync linked that is not among them is
  read on its own, and one NexHealth no longer has (404) is taken as deleted.
- NexHealth's sync status says whether the program last read and wrote the dental system: when it
  says it could not, that is the problem the settings page shows (the clinic's server may be off).
  Bookings sent meanwhile wait in NexHealth until the server is back.

No system is asked inside a database transaction. A read takes the clinic for TAKEN_FOR
(changes_check_at): another sweep leaves it alone, and should the worker die, the next takes it up.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import or_, select

from app.domain.appointment_status import BROKEN
from app.domain.dental_systems import INSTALLED_SYSTEMS
from app.domain.errors import CredentialsRejected, IncompleteAnswer, NotFound, ProviderBusy, UnexpectedAnswer
from app.infrastructure.cache.resilience import optional_cache
from app.infrastructure.queue import async_redis
from app.integrations.crm.registry import crm_name
from app.integrations.practice.nexhealth.adapter import NexHealthPractice, as_event, day_window, read_visit
from app.integrations.practice.nexhealth.events import deleted_event
from app.integrations.practice.registry import practice_events_for, practice_provider, practice_system_for, \
    practice_system_name
from app.models.entities import Appointments, ClinicIntegrations, RegisteredClinics
from app.services.clinic_connections import PRACTICE
from app.services.clinic_health import as_utc
from app.services.clinic_time import zone
from app.services.practice_sending import CANNOT_ASK, CONNECTED, CONNECTING, PROBLEM, WAITING_FOR_FIRST_LOAD, Outcome
from app.services.practice_webhook_service import accept_practice_changes

logger = logging.getLogger(__name__)

READ_EVERY = timedelta(minutes=29)     # every 30 minutes (the sweep runs every 5): the webhook's safety net
READ_OVERLAP = timedelta(minutes=10)   # each read asks this much earlier than the last one began
RETRY_AFTER = timedelta(minutes=10)    # NexHealth could not be read
TAKEN_FOR = timedelta(minutes=5)       # a read under way: no other sweep starts it
# Changes are read for appointments starting in this window: a visit of the last month marked
# complete or missed counts on the dashboard; one moved two years on is still the clinic's.
CHANGES_PAST = timedelta(days=31)
CHANGES_FUTURE = timedelta(days=2 * 365)
CHANGE_PAGES = 10                       # 10,000 changes in one read
WINDOW_DAYS = 60                        # the hourly whole read: the first load's days
WINDOW_PAGES = 30
WHOLE_READ_EVERY = 60 * 60              # seconds
LOOKED_ALONE = 20                       # appointments read on their own per hourly read, at most
SWEEP_BUDGET_SECONDS = 60
SWEEP_LIMIT = 40


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def read_due(db, *, now: datetime | None = None) -> dict:
    """The sweep's part: read every clinic whose read is due, within SWEEP_BUDGET_SECONDS."""
    now = now or _now()
    deadline = time.monotonic() + SWEEP_BUDGET_SECONDS
    clinic_ids = list(await db.scalars(
        select(ClinicIntegrations.clinic_id)
        .join(RegisteredClinics, RegisteredClinics.id == ClinicIntegrations.clinic_id)
        .where(ClinicIntegrations.kind == PRACTICE, ClinicIntegrations.provider.in_(INSTALLED_SYSTEMS),
               ClinicIntegrations.first_load_done_at.is_not(None), RegisteredClinics.is_disabled.is_(False),
               or_(ClinicIntegrations.changes_check_at.is_(None), ClinicIntegrations.changes_check_at <= now))
        .order_by(ClinicIntegrations.changes_check_at.asc().nulls_first()).limit(SWEEP_LIMIT)))
    await db.commit()
    read = 0
    for clinic_id in clinic_ids:
        if time.monotonic() > deadline:
            break
        if await read_changes(db, clinic_id) is not None:
            read += 1
    return {"read": read, "due": len(clinic_ids)}


async def read_changes(db, clinic_id: UUID) -> Outcome | None:
    """Read the clinic's changes since it was last read, and take them. None when it is not time
    (switched off, its first load not finished, or another read has it)."""
    at = _now()
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True, with_for_update=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if (clinic is None or practice is None or clinic.is_disabled or practice.provider not in INSTALLED_SYSTEMS
            or practice.first_load_done_at is None
            or (practice.changes_check_at is not None and as_utc(practice.changes_check_at) > at
                and practice.changes_resend_from is None)):
        await db.commit()
        return None
    resend_from = practice.changes_resend_from
    since = as_utc(resend_from or practice.changes_owed_from or practice.first_load_done_at) - READ_OVERLAP
    practice.changes_check_at = at + TAKEN_FOR  # this read's
    await db.commit()

    system_name = practice_system_name(clinic)
    try:
        system = practice_system_for(clinic)
        if not isinstance(system, NexHealthPractice):
            raise LookupError(f"{system_name} is not read by FumiSync")
        rows = await system.client.appointments(at - CHANGES_PAST, at + CHANGES_FUTURE, pages=CHANGE_PAGES,
                                                updated_since=since)
        if rows is None:
            raise IncompleteAnswer(f"{system_name} has more changes since {since:%Y-%m-%d %H:%M} UTC than FumiSync "
                                   "reads at once")
    except (CredentialsRejected, LookupError) as exc:
        logger.warning("An installed dental system's changes could not be read: not linked",
                       extra={"clinic_id": str(clinic_id), "error": type(exc).__name__})
        return await _save(db, clinic_id, Outcome(False, f"FumiSync cannot reach the clinic's {system_name} yet: "
                                                         "our team links it once the program on its server is "
                                                         "installed."), at=at)
    except CANNOT_ASK as exc:
        logger.warning("An installed dental system's changes could not be read; read again later",
                       extra={"clinic_id": str(clinic_id), "error": type(exc).__name__})
        return await _save(db, clinic_id, Outcome(None, busy=isinstance(exc, ProviderBusy)), at=at)

    events = [as_event(row, system.tz) for row in rows]
    events += await _look_whole(db, clinic, system)
    if events:
        clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
        await accept_practice_changes(db, clinic, events=events, reader=practice_events_for(practice_provider(clinic)))
    problem = await _server_problem(db, clinic_id, system)
    return await _save(db, clinic_id, Outcome(True, problem), at=at, read_from=at, resent_from=resend_from)


async def _save(db, clinic_id: UUID, outcome: Outcome, *, at: datetime, read_from: datetime | None = None,
                resent_from: datetime | None = None) -> Outcome:
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True, with_for_update=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is None:
        await db.commit()
        return outcome
    if outcome.connected is None:
        practice.changes_check_at = at + (READ_EVERY if outcome.busy else RETRY_AFTER)
        await db.commit()
        return outcome
    practice.changes_problem = outcome.problem
    practice.changes_check_at = at + READ_EVERY
    if outcome.connected:
        practice.changes_connected_at = practice.changes_connected_at or at
        # Read from here next time: everything changed before this read began was in it.
        if read_from is not None and practice.changes_resend_from == resent_from:
            practice.changes_owed_from = read_from
            practice.changes_resend_from = None
    await db.commit()
    return outcome


# ------------------------------------------------------------------ the hourly whole read

@optional_cache
async def _whole_read_due(clinic_id: UUID) -> bool | None:
    """True once an hour per clinic, whichever process asks: the first to ask in the hour."""
    return bool(await async_redis.set(f"installed:whole-read:{clinic_id}", "1", nx=True, ex=WHOLE_READ_EVERY))


async def _look_whole(db, clinic: RegisteredClinics, system: NexHealthPractice) -> list[dict]:
    """Once an hour: the appointments FumiSync linked in the coming 60 days that the dental system
    no longer has, as deleted events. Never fails the read it is part of: it is tried next hour."""
    if not await _whole_read_due(clinic.id):
        return []
    tz = zone(clinic.clinic_timezone)
    first_day = datetime.now(tz).date()
    last_day = first_day + timedelta(days=WINDOW_DAYS)
    try:
        rows = await system.client.appointments(*day_window(first_day, last_day, tz), pages=WINDOW_PAGES)
    except CANNOT_ASK as exc:
        logger.warning("The hourly read of an installed dental system failed",
                       extra={"clinic_id": str(clinic.id), "error": type(exc).__name__})
        return []
    if rows is None:
        return []
    there = {visit.appointment_id for visit in map(_visit_or_none(system), rows) if visit and not visit.deleted}
    linked = list(await db.scalars(select(Appointments.AptNum).where(
        Appointments.clinic_id == clinic.id, Appointments.AptNum.is_not(None), Appointments.status != BROKEN,
        Appointments.date >= first_day.isoformat(), Appointments.date <= last_day.isoformat())))
    await db.commit()
    events = [as_event(row, tz) for row in rows if row.get("deleted") is True]
    for appointment_id in sorted(set(linked) - there)[:LOOKED_ALONE]:
        try:
            row = await system.client.appointment(appointment_id)
        except NotFound:
            events.append(deleted_event(appointment_id, clinic.clinic_timezone))
            continue
        except CANNOT_ASK:
            continue
        events.append(as_event(row, tz))  # moved out of the window, or to another location: as it is now
    return events


def _visit_or_none(system: NexHealthPractice):
    def read(row: dict):
        try:
            return read_visit(row, system.tz)
        except UnexpectedAnswer:
            return None
    return read


async def _server_problem(db, clinic_id: UUID, system: NexHealthPractice) -> str | None:
    """What the clinic's server may be keeping from the dental system, in the clinic's words; None
    when nothing is known to be wrong."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    await db.commit()
    name, crm = system.name, crm_name(clinic.crm_type) if clinic is not None else "the CRM"
    try:
        statuses = await system.client.sync_status()
    except CANNOT_ASK:
        return None
    for row in statuses:
        locations = row.get("locations")
        if isinstance(locations, list) and locations and all(
                isinstance(item, dict) and item.get("id") != system.client.location_id for item in locations):
            continue
        if row.get("read_status") == "red" or row.get("write_status") == "red":
            since = row.get("read_status_at") if row.get("read_status") == "red" else row.get("write_status_at")
            return (f"The program on the clinic's server has not reached {name} since {since or 'a while'}. Check that "
                    f"the server is on: bookings from {crm} wait until it is, and changes made in {name} reach "
                    f"{crm} once it is.")
    return None


def status(clinic: RegisteredClinics) -> dict:
    """The settings page's view of the clinic's changes, in its team's words."""
    practice = clinic.connection(PRACTICE)
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    if practice is None or practice.first_load_done_at is None:
        state, message = WAITING_FOR_FIRST_LOAD, (f"FumiSync starts reading {system}'s changes once the clinic's "
                                                  "first load is finished.")
    elif practice.changes_problem:
        state, message = PROBLEM, practice.changes_problem
    elif practice.changes_connected_at is None:
        state, message = CONNECTING, f"FumiSync is reading {system}'s changes for the first time."
    else:
        state, message = CONNECTED, (f"FumiSync reads {system}'s changes every few minutes, and sends them to {crm}.")
    return {"computer_name": None, "status": state, "message": message,
            "connected_at": practice.changes_connected_at if practice is not None else None,
            "last_change_at": practice.last_change_at if practice is not None else None}
