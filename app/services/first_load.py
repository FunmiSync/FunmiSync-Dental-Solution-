"""A new clinic's start (owner, 2026-12-09): its keys are tested first, and only when both systems
say yes is anything copied: its dental system's appointments of the coming 60 days, to its CRM.
Then the dental system sends its changes (practice_changes.first_load_finished).

1. Registration saves the clinic's row (clinic_first_loads, stage testing_keys) in the clinic's own
   commit, then rings the worker (line_queue.ring_first_load). The sweep rings it should that ring
   be lost.
2. The keys. Each system is asked something harmless with them (no patient data), and only its
   yes, a 200, counts.
   - A system says a key is not correct: nothing is copied, and the clinic's team is told which
     key, by email and in the bell (sync_alerts). Saving new keys on the settings page starts it
     again (keys_saved). OpenDental refuses its two keys together and does not say which one is
     wrong: both are named.
   - A system does not answer (down, slow, the office's API service off): the keys are tested again
     every 10 minutes, and after an hour the team is told the clinic is waiting for it.
3. The load. The dental system's appointments dated from the clinic's today to 60 days on join the
   clinic's line as its first load: after its live changes, as bulk work (their calls to the
   dental system take only turns no live change wants), with the CRM's automations off (owner,
   2026-12-08), and not billed (my default). Each is matched to the booking the CRM already has
   for the patient at that time before one is made (crm_appointment_service). One the CRM already
   shows as the dental system does (FumiSync booked it) does not join. Each copy is dated when the
   appointments were read, so a live change made after it wins.
4. Done: once none of them holds the clinic's later changes any more (waiting its first turn, or a
   short wait), the dental system is told to send its changes, from the moment the appointments
   were read: a change made while they were being copied is sent too. One that failed keeps its
   retries in the line, and its alert stays open. So live changes may start while some of the
   first load still fails: the settings page tells the two apart (status, Codex review #7,
   2026-12-11). It says copied only once every one went through; until then how many are left,
   how many failed so far, and in the end how many never could be. A row the dental system sent
   that FumiSync cannot read is held for our team, as the webhook holds it (services.quarantine;
   owner, 2026-12-16), and copied once replayed: until then the page never says every one was
   copied (review, 2026-12-16). Started again (clinic_switch_on),
   only the new load's appointments are counted: the earlier one's failures are not this one's.

No system is asked inside a database transaction. A job takes the test or the read for TAKEN_FOR:
a second job leaves it alone, and should the worker die, the sweep takes it up once that passes.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import and_, func, or_, select

from app.domain.dental_systems import is_installed
from app.domain.errors import (
    CredentialsRejected, IncompleteAnswer, IntegrationError, RequestRefused, UnexpectedAnswer,
)
from app.infrastructure import line_queue
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.infrastructure.pacer import bulk_work
from app.integrations.crm.registry import crm_adapter_for, crm_name
from app.integrations.practice.registry import (
    practice_events_for, practice_provider, practice_system_for, practice_system_name,
)
from app.models.entities import ClinicFirstLoad, InboundEvent, RegisteredClinics
from app.services import practice_changes, quarantine, sync_alerts
from app.services.appointment_service import PRACTICE_CREDENTIALS
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from app.services.clinic_connections import CRM, PRACTICE, credential
from app.services.clinic_health import as_utc
from app.services.clinic_line import DEAD, HOLDS_LATER_CHANGES, RETIRED, WAITING, practice_entry
from app.services.clinic_time import zone
from app.services.crm_appointment_service import CRM_CREDENTIALS, belongs_to, worth_queueing

logger = logging.getLogger(__name__)

FIRST_LOAD_DAYS = 60  # owner, 2026-12-08
TESTING_KEYS, KEYS_WRONG, LOADING, DONE = "testing_keys", "keys_wrong", "loading", "done"
INCOMPLETE = "incomplete"  # the settings page only: tried to the end, some never reached the CRM
TRIED_AGAIN = ("retrying", "needs_attention")  # failed so far: retried, the clinic alerted
NOT_COPIED = (DEAD, RETIRED)  # stopped for good: the dead queue (our team alerted), or refused
TEST_AGAIN_AFTER = timedelta(minutes=10)   # a system did not answer the test, or the read
TELL_WAITING_AFTER = timedelta(hours=1)    # then the clinic's team is told
TAKEN_FOR = timedelta(minutes=20)          # longer than a job may run (line_queue.JOB_TIMEOUT)
FIRST_LOAD_WAITING = "first_load_waiting"  # the alert: no answer to the key test for an hour
FIRST_LOAD_UNREADABLE = "first_load_unreadable"  # ours: the dental system's answer could not be read
CANNOT_ASK = (IntegrationError, CircuitBreakerOpenError)  # whatever stops a system from answering


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ when it starts

def start(db, clinic: RegisteredClinics) -> None:
    """A clinic was registered: its start, in the registration's own commit. The caller rings the
    worker after that commit (line_queue.ring_first_load)."""
    db.add(ClinicFirstLoad(clinic_id=clinic.id, stage=TESTING_KEYS, test_at=_now()))


async def keys_saved(db, clinic: RegisteredClinics) -> bool:
    """New keys were saved on the settings page: test them now, unless the first load is already
    copying or done. In the caller's transaction; True when the caller should ring the worker
    after its commit. A clinic registered before starts this way (it has no row yet)."""
    practice = clinic.connection(PRACTICE)
    if practice is None or practice.first_load_done_at is not None:
        return False
    load = await _row(db, clinic.id, lock=True)
    if load is None:
        load = ClinicFirstLoad(clinic_id=clinic.id)
        db.add(load)
    elif load.stage not in (TESTING_KEYS, KEYS_WRONG):
        return False
    load.stage, load.test_at, load.untested_since, load.problem, load.read_at = TESTING_KEYS, _now(), None, None, None
    return True


async def start_again(db, clinic: RegisteredClinics) -> None:
    """The clinic was switched back on after more than 30 days, or before its first load had
    finished (owner, 2026-12-09; clinic_switch_on): it starts again like a new clinic, its keys
    tested and then its coming appointments copied. In the caller's transaction; the caller rings
    the worker after its commit (line_queue.ring_first_load). Each copy is matched to what the CRM
    already has, so what was copied before is not booked twice."""
    load = await _row(db, clinic.id, lock=True)
    if load is None:  # registered before clinic_first_loads existed
        load = ClinicFirstLoad(clinic_id=clinic.id)
        db.add(load)
    load.stage, load.test_at, load.untested_since, load.problem = TESTING_KEYS, _now(), None, None
    load.read_at = load.appointments = load.queued = load.unreadable = None


async def due(db) -> list[UUID]:
    """The clinics whose start the sweep rings: keys due a test (or a read due again), and loads
    being copied, to see whether they are done. Not a switched-off clinic: switched on again, it
    is due at once."""
    at = _now()
    return list((await db.scalars(
        select(ClinicFirstLoad.clinic_id).join(RegisteredClinics, RegisteredClinics.id == ClinicFirstLoad.clinic_id)
        .where(RegisteredClinics.is_disabled.is_(False),
               or_(and_(ClinicFirstLoad.stage == TESTING_KEYS, ClinicFirstLoad.test_at <= at),
                   ClinicFirstLoad.stage == LOADING)))).all())


async def loading(db, clinic_ids: list[UUID]) -> set[UUID]:
    """Which of these clinics' first loads is under way: their appointments read, or being read."""
    if not clinic_ids:
        return set()
    return set((await db.scalars(select(ClinicFirstLoad.clinic_id).where(
        ClinicFirstLoad.clinic_id.in_(clinic_ids), ClinicFirstLoad.stage == LOADING))).all())


# ------------------------------------------------------------------ a step

async def run(db, clinic_id: UUID) -> str:
    """Take the clinic's start as far as it goes now (the worker's job). Returns what it did."""
    at = _now()
    load = await _row(db, clinic_id, lock=True)
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True) if load is not None else None
    if load is None or clinic is None or clinic.is_disabled or load.stage in (KEYS_WRONG, DONE):
        await db.commit()
        return "nothing to do"
    if load.stage == LOADING and load.queued is not None:
        return await _finish_if_done(db, clinic, load)
    if load.test_at is not None and as_utc(load.test_at) > at:
        await db.commit()
        return "not due"
    load.test_at = at + TAKEN_FOR  # this job's: another one finds it not due
    testing, keys = load.stage == TESTING_KEYS, _keys_from(clinic)
    await db.commit()
    if testing:
        passed = await _test_keys(db, clinic, keys)
        if passed != "passed":
            return passed
    return await _read(db, clinic_id)


async def _test_keys(db, clinic: RegisteredClinics, keys: tuple) -> str:
    wrong, unanswered, answered = await _ask_both(clinic)
    load = await _row(db, clinic.id, lock=True)
    clinic = await db.get(RegisteredClinics, clinic.id, populate_existing=True)
    if load is None or clinic is None or load.stage != TESTING_KEYS or _keys_from(clinic) != keys:
        # New keys were saved meanwhile: their own test is due (keys_saved), this answer is not theirs.
        await db.commit()
        return "keys changed"
    at = _now()
    if wrong:
        load.stage, load.test_at, load.untested_since = KEYS_WRONG, None, None
        load.problem = " ".join(wrong.values())
    elif unanswered:
        load.untested_since = load.untested_since or at
        load.test_at = at + TEST_AGAIN_AFTER
        load.problem = (f"FumiSync could not reach {' or '.join(unanswered)} to test the clinic's keys yet. It tries "
                        "again every 10 minutes, and copies nothing before both have answered.")
    else:
        load.stage, load.read_at, load.queued, load.problem, load.untested_since = LOADING, at, None, None, None
        load.test_at = at + TAKEN_FOR  # still this job's: it reads the appointments next
    waited_long = load.untested_since is not None and at - as_utc(load.untested_since) >= TELL_WAITING_AFTER
    problem = load.problem
    await db.commit()

    settled = answered + ([] if unanswered else [FIRST_LOAD_WAITING])
    if settled:
        await sync_alerts.resolve_codes(db, clinic, settled)
    for code, message in wrong.items():
        await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.CLINIC, code=code, subject="clinic",
                                      message=message)
    if not wrong and waited_long:
        await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.CLINIC, code=FIRST_LOAD_WAITING,
                                      subject="clinic", message=problem)
    await db.commit()
    if wrong:
        logger.warning("A new clinic's keys are not correct: nothing is copied",
                       extra={"clinic_id": str(clinic.id), "wrong": sorted(wrong)})
        return "keys wrong"
    return "keys not tested" if unanswered else "passed"


async def _ask_both(clinic: RegisteredClinics) -> tuple[dict[str, str], list[str], list[str]]:
    """Ask the dental system and the CRM with the clinic's keys. Returns (the keys a system said
    are not correct: {alert code: what the clinic is told}, the systems that did not answer, the
    alert codes of the keys a system said yes to)."""
    wrong, unanswered, answered = {}, [], []
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    settings_page = "Save the right one on the clinic's settings page: the clinic's first load starts as soon as it is."
    try:
        await practice_system_for(clinic).check_keys()
    except (CredentialsRejected, RequestRefused) as exc:
        wrong[PRACTICE_CREDENTIALS] = _keys_refused(clinic, system, exc)
    except LookupError:
        wrong[PRACTICE_CREDENTIALS] = f"FumiSync cannot connect to {system} yet, so the clinic's keys cannot be tested."
    except CANNOT_ASK as exc:
        unanswered.append(system)
        logger.info("A new clinic's dental-system keys could not be tested yet",
                    extra={"clinic_id": str(clinic.id), "reason": type(exc).__name__})
    else:
        answered.append(PRACTICE_CREDENTIALS)

    connection, adapter = clinic.connection(CRM), crm_adapter_for(clinic.crm_type)
    api_key, location = credential(connection, "api_key"), connection.account_ref if connection else None
    if adapter is None:
        wrong[CRM_CREDENTIALS] = f"FumiSync cannot connect to {crm} yet, so the clinic's {crm} key cannot be tested."
        return wrong, unanswered, answered
    if not api_key or not location:
        wrong[CRM_CREDENTIALS] = f"The clinic's {crm} key or location id is missing. {settings_page}"
        return wrong, unanswered, answered
    try:
        await adapter.account_timezone(api_key=api_key, account_ref=location)
    except CredentialsRejected:
        wrong[CRM_CREDENTIALS] = (f"{crm} says the clinic's {crm} API key is not correct for location {location}. "
                                  f"Check the key, and that it is this location's. {settings_page}")
    except RequestRefused:  # NotFound included
        wrong[CRM_CREDENTIALS] = (f"{crm} says the clinic's {crm} location id {location} is not correct: it has no "
                                  f"such location for this key. Check the location id. {settings_page}")
    except CANNOT_ASK as exc:
        unanswered.append(crm)
        logger.info("A new clinic's CRM key could not be tested yet",
                    extra={"clinic_id": str(clinic.id), "reason": type(exc).__name__})
    else:
        answered.append(CRM_CREDENTIALS)
    return wrong, unanswered, answered


async def _read(db, clinic_id: UUID) -> str:
    """Read the appointments of the clinic's coming days, and add them to its line in one commit."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    await db.commit()
    first_day = datetime.now(zone(clinic.clinic_timezone)).date()
    last_day = first_day + timedelta(days=FIRST_LOAD_DAYS)
    system = practice_system_name(clinic)
    try:
        with bulk_work():  # the clinic's live changes, and other clinics' on its server, go first
            events = await practice_system_for(clinic).scheduled_events(first_day, last_day)
    except CredentialsRejected:
        return await _keys_rejected_while_reading(db, clinic, system)
    except CANNOT_ASK as exc:
        return await _read_again_later(db, clinic, system, exc)
    return await _queue(db, clinic, events, first_day=first_day, last_day=last_day)


async def _queue(db, clinic: RegisteredClinics, events: list[dict], *, first_day: date, last_day: date) -> str:
    load = await _row(db, clinic.id, lock=True)
    if load is None or load.stage != LOADING or load.queued is not None:
        await db.commit()  # new keys were saved meanwhile, or another job got there first
        return "nothing to do"
    reader = practice_events_for(practice_provider(clinic))
    logs = AppointmentSyncLogService(db)
    queued = 0
    unreadable: list[tuple[dict, BaseException]] = []
    last_log = None
    for event in events:
        try:
            change = reader.to_change(event)
        except quarantine.UNREADABLE as exc:
            unreadable.append((event, exc))  # held for our team, as the webhook holds them
            logger.warning("The first load holds a row FumiSync cannot read for our team",
                           extra={"clinic_id": str(clinic.id), "reason": quarantine.sanitize(exc)})
            continue
        if not belongs_to(clinic, change) or not await worth_queueing(db, clinic, change):
            continue  # another clinic's, not a visit, a chair the clinic does not sync, or already right
        inbound, sync_input = await practice_entry(db, clinic, event=event, change=change,
                                                   first_load_read_at=load.read_at)
        last_log = logs.build_sync_log(sync_input, change_key=await logs.free_change_key(sync_input))
        inbound.sync_log_id = last_log.id
        db.add(last_log)
        db.add(inbound)
        queued += 1
    load.appointments, load.queued, load.test_at = len(events) - len(unreadable), queued, None
    load.unreadable = len(unreadable)
    if unreadable:
        # In the same commit: copied and held, or neither (OperationFailed: the job reads again).
        await quarantine.hold_changes(db, rows=unreadable, provider=practice_provider(clinic), clinic=clinic,
                                      source=quarantine.FIRST_LOAD, first_load_read_at=load.read_at, commit=False)
    await db.commit()
    logger.info("A new clinic's first load joined its line",
                extra={"clinic_id": str(clinic.id), "from": first_day.isoformat(), "to": last_day.isoformat(),
                       "read": len(events), "queued": queued, "unreadable": len(unreadable)})
    if unreadable:
        await quarantine.tell_team(db, quarantine.Whose(clinic.id))
    if last_log is not None:
        await logs.publish_change(last_log)  # once: the clinic's sync log page reloads
        await line_queue.wake_clinic(clinic.id)
    return await _finish_if_done(db, clinic, await _row(db, clinic.id, lock=True))


async def _finish_if_done(db, clinic: RegisteredClinics, load: ClinicFirstLoad) -> str:
    """Done once none of the first load's appointments holds the clinic's later changes: then
    the dental system sends its changes, owed from when they were read. Safe to repeat."""
    still = await db.scalar(select(func.count()).select_from(InboundEvent).where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.first_load.is_(True),
        InboundEvent.processing_status.in_(HOLDS_LATER_CHANGES)))
    read_at = load.read_at
    await db.commit()
    if still:
        return "loading"
    # First, then the row: should the worker stop in between, the sweep finds it loading, and
    # telling the system again changes nothing.
    await practice_changes.first_load_finished(db, clinic.id, owed_from=as_utc(read_at) if read_at else None)
    load = await _row(db, clinic.id, lock=True)
    if load is not None and load.stage == LOADING:
        load.stage = DONE
    await db.commit()
    logger.info("A new clinic's first load is done", extra={"clinic_id": str(clinic.id)})
    return "done"


async def _keys_rejected_while_reading(db, clinic: RegisteredClinics, system: str) -> str:
    """The keys worked for the test, then not for the read: changed in the dental system meanwhile."""
    load = await _row(db, clinic.id, lock=True)
    if load is None or load.stage != LOADING or load.queued is not None:
        await db.commit()
        return "nothing to do"
    message = _keys_refused(clinic, system, CredentialsRejected())
    load.stage, load.test_at, load.read_at, load.problem = KEYS_WRONG, None, None, message
    await db.commit()
    await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.CLINIC, code=PRACTICE_CREDENTIALS,
                                  subject="clinic", message=message)
    return "keys wrong"


async def _read_again_later(db, clinic: RegisteredClinics, system: str, exc: Exception) -> str:
    """The appointments could not be read now. Read again in 10 minutes, still owed from the first
    try: nothing of the clinic is copied before then. An answer FumiSync cannot read is ours."""
    load = await _row(db, clinic.id, lock=True)
    if load is None or load.stage != LOADING or load.queued is not None:
        await db.commit()
        return "nothing to do"
    load.test_at = _now() + TEST_AGAIN_AFTER
    load.problem = (f"FumiSync could not read {system}'s appointments of the coming {FIRST_LOAD_DAYS} days yet. It "
                    "tries again every 10 minutes.")
    await db.commit()
    logger.warning("A new clinic's appointments could not be read; read again later",
                   extra={"clinic_id": str(clinic.id), "reason": type(exc).__name__})
    if isinstance(exc, (UnexpectedAnswer, IncompleteAnswer)):
        await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.INTERNAL, code=FIRST_LOAD_UNREADABLE,
                                      subject="clinic", message=f"The first load could not read {system}: {exc}")
    return "read again later"


def _keys_refused(clinic: RegisteredClinics, system: str, exc: Exception) -> str:
    """What the clinic is told when its dental system refuses its keys."""
    settings_page = "Save the right one on the clinic's settings page: the clinic's first load starts as soon as it is."
    if is_installed(practice_provider(clinic)):
        # No keys of the clinic's own: FumiSync's team linked the program on its server.
        return (f"{system} does not let FumiSync reach the clinic yet, so nothing is copied. Contact FumiSync: our "
                "team checks the link to the program on the clinic's server. Saving the chairs again on this page "
                "starts the clinic's first load once it works.")
    if isinstance(exc, CredentialsRejected):
        return (f"{system} says the clinic's {system} keys are not correct: it refused the developer key and the "
                f"customer key, and does not say which of the two is wrong. Check both. {settings_page}")
    return (f"{system} refused to answer with the clinic's {system} keys for clinic number {clinic.clinic_number} "
            f"({exc}). Check the developer key, the customer key and the clinic's number in {system}. {settings_page}")


async def replay_row(db, clinic_id: UUID, event: dict, *, read_at: datetime | None,
                     replay: quarantine.Replay) -> None:
    """A first-load row FumiSync could not read, replayed by our team once the reader is fixed
    (services.quarantine): joins the line as the first load's other appointments did, dated when
    they were read (a live change since is newer, and wins), and matched to the CRM's booking
    before one is made. Only for the load that read it: one started again read it anew."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    load = await _row(db, clinic_id, lock=True)
    if clinic is None or load is None or load.read_at is None or read_at is None \
            or as_utc(load.read_at) != as_utc(read_at):
        raise quarantine.Superseded("the clinic's first load started again: its own read replaced this row")
    if clinic.is_disabled:
        raise quarantine.NotNow("the clinic is switched off")
    try:
        change = practice_events_for(practice_provider(clinic)).to_change(event)
    except quarantine.UNREADABLE as exc:
        raise quarantine.StillUnreadable(exc) from exc
    load.unreadable = max((load.unreadable or 0) - 1, 0)
    load.appointments = (load.appointments or 0) + 1
    if not belongs_to(clinic, change) or not await worth_queueing(db, clinic, change):
        await db.commit()
        quarantine.handled(replay, "a row of another clinic" if not belongs_to(clinic, change)
                           else "nothing in it for the CRM")
        return
    logs = AppointmentSyncLogService(db)
    inbound, sync_input = await practice_entry(db, clinic, event=event, change=change, first_load_read_at=load.read_at,
                                               replayed_at=replay.replayed_at)
    sync_log = logs.build_sync_log(sync_input, change_key=await logs.free_change_key(sync_input))
    inbound.sync_log_id = sync_log.id
    db.add(sync_log)
    db.add(inbound)
    load.queued = (load.queued or 0) + 1
    await quarantine.note_event(db, replay, inbound.id)
    await db.commit()
    quarantine.saved_event(replay, inbound.id)
    await logs.publish_change(sync_log)
    await line_queue.wake_clinic(clinic.id)


# ------------------------------------------------------------------ the settings page

async def status(db, clinic: RegisteredClinics) -> dict:
    """The settings page's view of the clinic's start, in its team's words."""
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    practice = clinic.connection(PRACTICE)
    load = await _row(db, clinic.id)
    if practice is not None and practice.first_load_done_at is not None:
        return await _after_live_changes_started(db, clinic, load, system=system, crm=crm)
    if load is None and is_installed(practice_provider(clinic)):
        return {"stage": "not_started", "message": f"Once {system} is connected, match the clinic's chairs to its "
                                                   f"{crm} calendars on this page to start copying its appointments.",
                "appointments": None, "left": None}
    if load is None:
        return {"stage": "not_started", "message": f"Save the clinic's {system} keys again on this page to start "
                                                   f"copying its appointments to {crm}.", "appointments": None, "left": None}
    if load.stage == KEYS_WRONG:
        return {"stage": KEYS_WRONG, "message": load.problem or "", "appointments": None, "left": None}
    if load.stage == LOADING and load.queued is not None:
        counts = await _outcomes(db, clinic.id, load)
        left = _count(counts, WAITING)
        return {"stage": LOADING, "message": f"Copying the clinic's appointments of the coming {FIRST_LOAD_DAYS} days "
                                             f"from {system} to {crm}: {left} of {load.queued} left."
                                             + _failing_so_far(counts) + _left_out(load, system),
                "appointments": load.queued, "left": left, "failed": _count(counts, NOT_COPIED),
                "unreadable": _unreadable(load)}
    if load.stage == LOADING:
        return {"stage": LOADING, "message": load.problem or f"Reading the clinic's appointments from {system}.",
                "appointments": None, "left": None}
    return {"stage": TESTING_KEYS, "message": load.problem or f"Testing the clinic's keys with {system} and {crm}.",
            "appointments": None, "left": None}


async def _after_live_changes_started(db, clinic: RegisteredClinics, load: ClinicFirstLoad | None, *, system: str,
                                      crm: str) -> dict:
    """The dental system sends its changes: whether every appointment of the first load reached the
    CRM is another matter. Copied only when every one went through (processed, or a newer change
    went through instead)."""
    counts = await _outcomes(db, clinic.id, load)
    total = load.queued if load is not None and load.queued is not None else sum(counts.values())
    left, failed, unread = _count(counts, WAITING), _count(counts, NOT_COPIED), _unreadable(load)
    live = f" New changes in {system} already go to {crm}."
    if left:
        return {"stage": LOADING, "message": f"Copying the clinic's appointments of the coming {FIRST_LOAD_DAYS} days "
                                             f"from {system} to {crm}: {left} of {total} left."
                                             + _failing_so_far(counts) + _left_out(load, system) + live,
                "appointments": total, "left": left, "failed": failed, "unreadable": unread}
    if failed or unread:
        missing = ([f"{failed} could not be: the sync log says which, and why"] if failed else []) + (
            [f"{unread} could not be read from {system}: FumiSync's team holds them, and copies them once "
             "they can be read"] if unread else [])
        return {"stage": INCOMPLETE, "message": f"{total - failed} of the clinic's {total + unread} appointments of the "
                                                f"coming {FIRST_LOAD_DAYS} days were copied from {system} to {crm}; "
                                                + "; ".join(missing) + "." + live,
                "appointments": total, "left": 0, "failed": failed, "unreadable": unread}
    return {"stage": DONE, "message": f"The clinic's appointments of the coming {FIRST_LOAD_DAYS} days were "
                                      f"copied from {system} to {crm}.",
            "appointments": load.queued if load else None, "left": 0, "failed": 0, "unreadable": 0}


async def _outcomes(db, clinic_id: UUID, load: ClinicFirstLoad | None) -> dict[str, int]:
    """How many of the clinic's first-load appointments are in each state of its line: this load's
    only, each dated when it read them (clinic_line.practice_entry). A load started again counts
    none of the earlier one's (review, 2026-12-16); one not read yet, none at all. A clinic
    registered before clinic_first_loads existed: all of them."""
    which = [InboundEvent.clinic_id == clinic_id, InboundEvent.first_load.is_(True)]
    if load is not None:
        if load.read_at is None:
            return {}
        which.append(InboundEvent.received_at >= load.read_at)
    rows = await db.execute(select(InboundEvent.processing_status, func.count()).where(*which)
                            .group_by(InboundEvent.processing_status))
    return {status: count for status, count in rows.all()}


def _unreadable(load: ClinicFirstLoad | None) -> int:
    return (load.unreadable or 0) if load is not None else 0


def _left_out(load: ClinicFirstLoad | None, system: str) -> str:
    unread = _unreadable(load)
    return (f" {unread} could not be read from {system}: FumiSync's team holds them, and copies them once they "
            "can be read." if unread else "")


def _count(counts: dict[str, int], statuses) -> int:
    return sum(counts.get(status, 0) for status in ((statuses,) if isinstance(statuses, str) else statuses))


def _failing_so_far(counts: dict[str, int]) -> str:
    failing = _count(counts, TRIED_AGAIN)
    return (f" {failing} of them could not be copied yet and are tried again: the clinic's alerts say why."
            if failing else "")


# ------------------------------------------------------------------ helpers

async def _row(db, clinic_id: UUID, *, lock: bool = False) -> ClinicFirstLoad | None:
    query = select(ClinicFirstLoad).where(ClinicFirstLoad.clinic_id == clinic_id).limit(1)
    if lock:
        query = query.with_for_update()
    return await db.scalar(query.execution_options(populate_existing=True))


def _keys_from(clinic: RegisteredClinics) -> tuple:
    """When each of the clinic's keys was last saved: a test's answer is only for those."""
    return tuple(as_utc(c.keys_changed_at) if c is not None and c.keys_changed_at else None
                 for c in (clinic.connection(PRACTICE), clinic.connection(CRM)))
