"""Each clinic's line of CRM events: which event goes next, and what each outcome means.

Postgres holds the line: the webhook saves every event in inbound_events as "queued"
and rings the clinic's doorbell (app.infrastructure.line_queue). A worker then takes the
clinic's lock and calls take_turn, which works through the clinic's waiting events,
oldest first. This module is the rules; the worker only supplies a session and the lock.

No event is dropped, whatever its age (the one exception: the events older code saved under a
CRM name no adapter answers to, retired unsent by migration f4a100000018). One that does not
go through yet:
- The CRM keeps another clock than the clinic: asked once a turn, before anything is sent,
  because a change read on the wrong clock is booked hours off. The clinic's line pauses and
  the clinic is alerted; it is asked again every 10 minutes for as long as it takes, and this
  never counts as a retry.
- The dental system does not answer: the clinic's line pauses and tries again (2, 5, then
  15 minutes apart) for as long as it takes; this never counts as a retry. After an hour
  the clinic is alerted.
- The dental system asks FumiSync to slow down (429), or FumiSync's own pace for its database
  has no free turn: the clinic's line pauses as long as it asked (BUSY_WAIT when it did not say),
  then goes on in order. No outage: no retry is used, nobody is alerted, the clinic's health is
  unchanged. Another program's burst on the same server must never look like the system down.
- A timed-out booking whose outcome is not settled: the event waits and is looked at
  again shortly (it settles within PRACTICE_NOT_DONE_AFTER); not counted either.
- Anything else, ours or the clinic's (rejected API keys, chair mapping, patient match,
  no free slot, a request the system refuses, an outcome a person must settle): retried
  after 1 minute, 5 minutes, 30 minutes, 2 hours and 6 hours. A clinic problem alerts the
  clinic at the first failure (sync_alerts). If the fifth retry fails too, the event goes
  to the dead queue ("dead"): kept, never sent again on its own, and our team is alerted.
  `tools.sync_line replay` resends it once the cause is fixed. A resent change is bulk work: its
  calls to the dental system take only turns no live change is waiting for (app.infrastructure.pacer).
- A dental-system change tried before (it waited, was retried, or was resent) first reads the
  appointment as the system shows it now and syncs that, never its saved copy: a resend can
  never put an old time or status back in the CRM. A newer change that went through first
  closes the old one as superseded, so it is never resent at all.
A clinic's first load (services.first_load) joins its line too: its appointments of the coming
60 days, each as the dental system showed it when they were read. They go after the clinic's live
changes, as bulk work, with the CRM's automations off, not billed. A problem they meet alerts the
clinic once for each kind of problem, not once per appointment.
A later change to the same appointment waits only behind short waits (an outage, a
timed-out booking being checked). Otherwise it goes through, and the older event closes
as superseded, because the newest change wins anyway.
A disabled clinic's webhooks are refused, so nothing new arrives; events already in its
line wait, untouched, until it is enabled again.

Commits: each outcome below commits its own event, sync log and alert changes. Clinic
health is recorded once per event, as its own step, from what the dental system did.
"""
import logging
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from app.domain.dental_systems import is_installed
from app.domain.errors import CredentialsRejected, ProviderBusy, ProviderUnavailable, RequestRefused
from app.domain.operations import OutcomeNotKnownYet, ReconciliationRequired
from app.infrastructure import line_queue
from app.infrastructure.cache.dso_clinic_page_cache import invalidate_dso_clinic_list_cache
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.infrastructure.database import reload_expired
from app.infrastructure.pacer import bulk_work
from app.integrations.crm.ports import AppointmentChange
from app.integrations.practice.ports import PracticeChange
from app.integrations.crm.registry import crm_account_for, crm_adapter_for, crm_name
from app.integrations.practice.registry import (
    practice_events_for, practice_provider, practice_system_for, practice_system_name,
)
from app.models.entities import (
    AppointmentSyncLog, Appointments, InboundEvent, RegisteredClinics, SyncDirection, SyncFailureSource,
)
from app.schemas.api import AppointmentRequest, patient_model
from app.security.encryption import decode_json_secret, encrypt_json_secret, fingerprint_value, hash_lookup
from app.services.clinic_connections import CRM, PRACTICE, credential
from app.services import crm_clock, practice_writes, sync_alerts
from app.services.appointment_service import (
    PATIENT_CHANGED, PATIENT_MATCH, PRACTICE_CREDENTIALS, PRACTICE_REFUSED, PRACTICE_UNREACHABLE,
    AppointmentService, ClinicProblem, CustomerConfigurationSyncError, PracticeSyncError, call_practice,
    keys_rejected_message,
)
from app.services.appointment_sync_log_helper import AppointmentSyncLogService, SyncLogInput
from app.services.audit_logs import Actor, record_audit, record_event, support
from app.services.clinic_time import format_local, same_clock, zone
from app.services.clinic_health import (
    KEY_CHECKS, KEYS_REJECTED, AnswerTracker, as_utc, clear_keys_rejected, mark_keys_rejected,
    mark_od_unreachable, opendental_paused_until, record_practice_answered, unreachable_too_long,
    waiting_for_new_keys,
)
from app.services.crm_appointment_service import (
    CRM_CREDENTIALS, CrmAppointmentService, CrmUnavailable, call_crm, line_key, linked_row,
)
from app.services.patient_creation import PatientMatchError, PatientService

logger = logging.getLogger(__name__)

WAITING = ("queued", "waiting", "retrying", "needs_attention", "processing")  # "processing": its worker died
DEAD = "dead"  # stopped after MAX_RETRIES retries; kept until tools.sync_line replay resends it
# "retired": closed unsent by FumiSync, kept for the record, never sent (migration f4a100000018:
# months old, saved by older code under a CRM name no adapter answers to).
RETIRED = "retired"
DONE = ("processed", "superseded", RETIRED)
# Short waits keep a later change to the same appointment behind them; long ones do not.
HOLDS_LATER_CHANGES = ("queued", "waiting", "processing")
BATCH_SIZE = 20             # events per turn, then other clinics get the worker
# Waits before each retry; after the last one fails, the event goes to the dead queue.
RETRY_AFTER = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30),
               timedelta(hours=2), timedelta(hours=6))
MAX_RETRIES = len(RETRY_AFTER)
LOOK_AGAIN_SOON = timedelta(minutes=2)    # a timed-out booking the system may still show
CRM_LOOK_AGAIN = timedelta(minutes=5)     # the CRM did not answer a dental-system change: it waits, then goes
CRM_TIMEZONE = "crm_timezone"             # the alert: the CRM keeps another clock than the clinic
CLOCK_CHECK_EVERY = timedelta(minutes=10)  # how often a line held for it asks the CRM again
# The dental system asked to slow down: the line waits as long as it asked, within these bounds,
# and BUSY_WAIT when it did not say.
BUSY_WAIT = timedelta(seconds=30)
BUSY_WAIT_AT_LEAST = timedelta(seconds=5)
BUSY_WAIT_AT_MOST = timedelta(hours=1)
# A dental-system change's saved copy is used on its first try only while it is this fresh (Codex
# review, 2026-12-09). One that waited longer (the line held up by an outage) is read again, so an
# old time is never put in the CRM, its automations reacting to it, before a later change undoes it.
FRESH_FOR = timedelta(minutes=5)

# The kinds of failure, whichever dental system it is (app.domain.errors).
PRACTICE_DOWN = (CircuitBreakerOpenError, PracticeSyncError, ProviderUnavailable)
CLINIC_SIDE = (CustomerConfigurationSyncError, CredentialsRejected, RequestRefused)
# Alerts that close as soon as the dental system answers this clinic again.
PRACTICE_ANSWERED = (PRACTICE_CREDENTIALS, PRACTICE_UNREACHABLE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fresh(clinic: RegisteredClinics, event: InboundEvent) -> bool:
    """A dental-system change's saved copy is still what the system shows: it arrived within
    FRESH_FOR, and the clinic was not switched off since."""
    return _now() - as_utc(event.received_at) <= FRESH_FOR and not _switched_off_since(clinic, event)


def _switched_off_since(clinic: RegisteredClinics, event: InboundEvent) -> bool:
    """The clinic was switched off after the event arrived. While it is off, both webhooks turn its
    changes away, so a later one that set this right may never have joined the line (Codex review,
    2026-12-09). Switching a clinic on again must keep disabled_at, the last time it was switched off."""
    return clinic.disabled_at is not None and as_utc(clinic.disabled_at) >= as_utc(event.received_at)


# ------------------------------------------------------------------ the line

@dataclass
class Turn:
    handled: int = 0
    more_ready: bool = False            # stopped at the batch size with events still ready
    wake_at: datetime | None = None     # when the soonest waiting event becomes ready


async def take_turn(db, clinic_id: UUID, *, batch_size: int = BATCH_SIZE) -> Turn:
    """Process up to batch_size of the clinic's ready events, oldest first. The caller holds the clinic's lock."""
    turn = Turn()
    clock_checked = False
    for _ in range(batch_size):
        clinic = await load_clinic(db, clinic_id)
        if clinic is None:
            return turn
        at = _now()
        event = await ready_event(db, clinic, at)
        if event is None:
            turn.wake_at = await _soonest_ready(db, clinic, at)
            return turn
        if not clock_checked:
            # Once a turn, and only with something to send.
            clock_checked = True
            if not await crm_keeps_clinic_clock(db, clinic, event):
                turn.wake_at = await _soonest_ready(db, clinic, _now())
                return turn
        await process_event(db, clinic, event)
        turn.handled += 1
    turn.more_ready = True
    return turn


async def ready_event(db, clinic: RegisteredClinics, at: datetime) -> InboundEvent | None:
    """The clinic's next event to process, or None: nothing ready, the line is paused, or
    the clinic is disabled (its events wait until it is enabled again). A live change goes before
    the first load's appointments: a person may be waiting on it, while they wait for nobody.
    Changes to one appointment still go in the order they came (behind_an_earlier_one)."""
    if clinic.is_disabled or opendental_paused_until(clinic, at) or waiting_for_new_keys(clinic):
        return None
    return await db.scalar(
        select(InboundEvent).where(InboundEvent.clinic_id == clinic.id, _ready(at))
        # The clinic's live changes first, then its first load's appointments (first_load).
        .order_by(InboundEvent.first_load, InboundEvent.received_at, InboundEvent.id).limit(1)
        .execution_options(populate_existing=True)
    )


def _ready(at: datetime):
    """What makes an event ready at `at`, its clinic apart: waiting, its next try due, and not
    behind an earlier change to the same appointment. One rule for the worker that takes the event
    (ready_event) and the sweep that wakes its clinic (wake_waiting_clinics): with two, the sweep
    woke a clinic for an event its worker would not take, on every run (review, 2026-12-17)."""
    earlier = aliased(InboundEvent)
    behind_an_earlier_one = exists().where(
        earlier.clinic_id == InboundEvent.clinic_id,
        earlier.event_id == InboundEvent.event_id,  # the same CRM appointment
        earlier.processing_status.in_(HOLDS_LATER_CHANGES),
        _before_in_line(earlier, InboundEvent),
    )
    return and_(InboundEvent.processing_status.in_(WAITING),
                or_(InboundEvent.next_attempt_at.is_(None), InboundEvent.next_attempt_at <= at),
                ~behind_an_earlier_one)


def _before_in_line(event, than):
    """The line's order of two changes: by when they came, and two that came at one moment (a
    first load's appointments, rows replayed together) by id. The one order everywhere: which goes
    first, which waits behind which, and which a later one replaces (_after_success). `than`: an
    event, or the events of a query."""
    return or_(event.received_at < than.received_at,
               and_(event.received_at == than.received_at, event.id < than.id))


async def _soonest_ready(db, clinic: RegisteredClinics, at: datetime) -> datetime | None:
    if clinic.is_disabled or waiting_for_new_keys(clinic):
        return None  # nothing to schedule: it moves when it is enabled, or gets new keys
    paused_until = opendental_paused_until(clinic, at)
    if paused_until:
        return paused_until
    soonest = await db.scalar(select(func.min(InboundEvent.next_attempt_at)).where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.processing_status.in_(WAITING),
        InboundEvent.next_attempt_at > at))
    return as_utc(soonest) if soonest else None


async def load_clinic(db, clinic_id: UUID) -> RegisteredClinics | None:
    # populate_existing: another worker or request may have changed it since we last looked.
    return await db.get(RegisteredClinics, clinic_id, populate_existing=True)


async def practice_entry(db, clinic: RegisteredClinics, *, event: dict, change: PracticeChange,
                         first_load_read_at: datetime | None = None, received_at: datetime | None = None,
                         replayed_at: datetime | None = None) -> tuple[InboundEvent, SyncLogInput]:
    """A dental-system change's place in the clinic's line, and what its sync log shows; neither
    added yet (the webhook and the first load add them, each in its own transaction).
    first_load_read_at: one of the clinic's first-load appointments (services.first_load), as
    the dental system showed it then: a live change made after it is newer, and wins.
    received_at, replayed_at: a row FumiSync could not read at first, replayed by our team
    (services.quarantine): dated when it first arrived, so a change synced since wins, and replayed,
    so the line reads the appointment again before it changes the CRM, as bulk work."""
    row = await linked_row(db, clinic, change.appointment_id)
    inbound = InboundEvent(id=uuid4(), clinic_id=clinic.id, origin=PRACTICE, crm_type=clinic.crm_type,
                           event_id=line_key(change.appointment_id), payload=encrypt_json_secret(event),
                           processing_status="queued", job_id=str(uuid4()), first_load=first_load_read_at is not None,
                           replayed_at=replayed_at)
    if first_load_read_at is not None or received_at is not None:
        inbound.received_at = first_load_read_at if first_load_read_at is not None else received_at
    sync_input = SyncLogInput(
        clinic_id=clinic.id, inbound_event_id=inbound.id, pat_id=row.pat_id if row else None,
        appointment_id=row.id if row else None, contact_id="", event_id=row.event_id if row else None,
        apt_num=change.appointment_id, patient_name=None,
        date_str=change.start.date().isoformat() if change.start else "",
        start_str=f"{change.start:%H:%M}" if change.start else "", end_str=f"{change.end:%H:%M}" if change.end else "",
        appointment_status="Deleted" if change.deleted else (change.status or ""),
        direction=SyncDirection.OD_TO_CRM, payload=event)
    return inbound, sync_input




async def wake_waiting_clinics(db) -> list[UUID]:
    """Ring every clinic with work that is due now: the safety net for a lost job.

    Skipped: disabled clinics (their events wait until the clinic is enabled again), paused
    lines, events whose next try is still to come, and events waiting behind an earlier change to
    the same appointment (the earlier one's own job, or this sweep once it is due, moves both).
    Their own delayed job rings them on time, and if that job was lost this sweep picks them up as
    soon as they are due."""
    at = _now()
    clinic_ids = list((await db.scalars(
        select(InboundEvent.clinic_id).join(RegisteredClinics, RegisteredClinics.id == InboundEvent.clinic_id)
        # An event its worker would take (ready_event): the same rule, so none is woken for nothing.
        .where(_ready(at), RegisteredClinics.is_disabled.is_(False),
               or_(RegisteredClinics.sync_paused_until.is_(None), RegisteredClinics.sync_paused_until <= at),
               # Every key check failed: it waits for new keys, not for the cron.
               or_(RegisteredClinics.od_health_status.is_(None), RegisteredClinics.od_health_status != KEYS_REJECTED,
                   RegisteredClinics.practice_key_checks < KEY_CHECKS))
        .distinct())).all())
    for clinic_id in clinic_ids:
        await line_queue.wake_clinic(clinic_id)
    return clinic_ids


async def resume_after_new_keys(db, clinic_id: UUID, *, by: Actor) -> bool:
    """The clinic's dental-system keys were changed: stop waiting and try again at once.

    The settings page calls this when a clinic saves new keys. The next event is the check:
    if the keys work the line moves on in order; if not, the 10-minute checks start again.
    Returns False when the clinic does not exist. Recorded in the clinic's audit log with who
    did it: a person (the settings page) or FumiSync support (tools.sync_line)."""
    clinic = await load_clinic(db, clinic_id)
    if clinic is None:
        return False
    restart_after_new_keys(db, clinic, by=by)
    await db.commit()
    await _clinic_list_changed(clinic)
    await line_queue.wake_clinic(clinic_id)
    return True


def restart_after_new_keys(db, clinic: RegisteredClinics, *, by: Actor) -> None:
    """Stop waiting for new keys, with who did it in the clinic's log. Added to the caller's
    transaction: the settings page saves it with the new keys, so neither is saved without the
    other. The caller commits, then wakes the clinic (line_queue.wake_clinic)."""
    clear_keys_rejected(clinic)
    record_event(db, by=by, action="practice_keys_resumed", category="support" if by.kind == "support" else "settings",
                 summary=f"Restarted syncing after new {practice_system_name(clinic)} keys", clinic_id=clinic.id,
                 entity_type="clinic", entity_id=clinic.id)


async def replay_dead_events(db, *, by: str, clinic_id: UUID | None = None, event_id: UUID | None = None) -> int:
    """Resend events from the dead queue, once their cause is fixed: they rejoin their clinic's
    line in their original order with a fresh set of retries. Recorded in the audit log."""
    if not by.strip():
        raise ValueError("Say who is resending (by)")
    query = select(InboundEvent).where(InboundEvent.processing_status == DEAD)
    if event_id is not None:
        query = query.where(InboundEvent.id == event_id)
    if clinic_id is not None:
        query = query.where(InboundEvent.clinic_id == clinic_id)
    events = (await db.scalars(query)).all()
    logs = AppointmentSyncLogService(db)
    now = _now()
    for event in events:
        event.processing_status = "queued"
        event.attempt_count = 0
        event.next_attempt_at = None
        event.failure_reason = None
        event.processed_at = None
        event.replayed_at = now  # bulk work from now on: live changes go first
        record_audit(db, clinic_id=event.clinic_id, entity_type="inbound_event", entity_id=event.id,
                     action="replayed_from_dead_queue", source="tools", details={"by": by})
        await _save(db, await _sync_log_for(db, event), lambda log: logs.mark_waiting(
            log, reason=f"Resent by our team ({by})", failure_source=SyncFailureSource.NONE))
    for clinic_id_, count in Counter(event.clinic_id for event in events).items():
        changes = "change" if count == 1 else "changes"
        clinic = await db.get(RegisteredClinics, clinic_id_)
        system = practice_system_name(clinic) if clinic is not None else "the dental system"
        record_event(db, by=support(by), action="changes_resent", category="support",
                     summary=f"Resent {count} failed {changes} to {system}", clinic_id=clinic_id_,
                     entity_type="clinic", entity_id=clinic_id_)
    await db.commit()
    for clinic_id_ in {event.clinic_id for event in events}:
        clinic = await db.get(RegisteredClinics, clinic_id_)
        if clinic is not None:
            await sync_alerts.resolve_dead_queue_if_empty(db, clinic)
            await line_queue.wake_clinic(clinic_id_)
    return len(events)


# ------------------------------------------------------------------ one event

async def process_event(db, clinic: RegisteredClinics, event: InboundEvent) -> str:
    """Take one event as far as it can go now. Returns its new status."""
    logs = AppointmentSyncLogService(db)
    sync_log = await _sync_log_for(db, event)
    processing_was = event.processing_status
    event.processing_status = "processing"
    event.next_attempt_at = None
    await _save(db, sync_log, logs.mark_processing)

    system = practice_system_name(clinic)
    practice = None
    keys_rejected = False
    # Straight from the webhook, never tried: its saved copy is what the system showed moments ago.
    first_try = processing_was == "queued" and event.replayed_at is None and _fresh(clinic, event)
    try:
        practice = AnswerTracker(practice_system_for(clinic))
        # A resent change, and the first load's appointments, take only turns no live change wants.
        with bulk_work() if event.replayed_at is not None or event.first_load else nullcontext():
            status = await _apply_event(db, logs, clinic, event, sync_log, practice, first_try=first_try)
    except OutcomeNotKnownYet as exc:
        await _reload_after_failure(db, clinic, event, sync_log)
        status = await _wait(db, logs, event, sync_log, str(exc), until=_now() + LOOK_AGAIN_SOON)
    except ReconciliationRequired as exc:
        # A create whose answer was lost that the records do not settle (several matches, or one
        # staff may have moved): a person settles it with tools.stuck_operations. The event keeps
        # later changes behind it, because the create may already exist. A dental-system change
        # creates in the CRM, a CRM change in the dental system: the alert names where to look.
        await _reload_after_failure(db, clinic, event, sync_log)
        sent_to = crm_name(clinic.crm_type) if event.origin == PRACTICE else system
        status = await _count_failure(db, logs, clinic, event, sync_log, status="waiting",
                                      audience=sync_alerts.INTERNAL, code="outcome_unclear",
                                      subject=f"event:{event.id}", alert_now=True,
                                      message=f"Check {sent_to} with tools.stuck_operations: {exc}")
    except CrmUnavailable as exc:
        # A dental-system change writes to the CRM; a CRM change that waited while the clinic was
        # off reads it first. It waits without using its retries, and the clinic's other changes
        # carry on: the dental system itself answered.
        await _reload_after_failure(db, clinic, event, sync_log)
        status = await _wait(db, logs, event, sync_log, f"Waiting for {crm_name(clinic.crm_type)} to answer again",
                             until=_now() + CRM_LOOK_AGAIN, source=SyncFailureSource.CRM)
        logger.warning("The CRM did not answer; the change waits", extra={"clinic_id": str(clinic.id),
                                                                          "reason": str(exc)})
    except ProviderBusy as exc:
        # Before PRACTICE_DOWN: it is a ProviderUnavailable, but no outage.
        await _reload_after_failure(db, clinic, event, sync_log)
        return await _practice_busy(db, logs, clinic, event, sync_log, exc)
    except PRACTICE_DOWN as exc:
        await _reload_after_failure(db, clinic, event, sync_log)
        return await _practice_down(db, logs, clinic, event, sync_log, exc)  # it did not answer
    except CLINIC_SIDE as exc:
        await _reload_after_failure(db, clinic, event, sync_log)
        if clinic.is_disabled:
            # Disabled during this turn (the system's client then refuses): not the clinic's
            # keys. The event waits, untouched, until the clinic is enabled again.
            return await _wait(db, logs, event, sync_log, "Clinic is disabled; kept until it is enabled again",
                               until=None, source=SyncFailureSource.CUSTOMER_CONFIGURATION)
        problem = _as_clinic_problem(exc, system, installed=is_installed(practice_provider(clinic)))
        logger.warning("CRM event needs the clinic", extra={"clinic_id": str(clinic.id), "problem": problem.code})
        if problem.code == PRACTICE_CREDENTIALS:
            # Retrying cannot fix wrong keys, so this uses none of the event's retries.
            keys_rejected = True
            status = await _keys_rejected(db, logs, clinic, event, sync_log, problem)
        elif event.first_load:
            # One alert for each kind of problem the first load meets, not one per appointment: a
            # load copies weeks of them, and each alert is an email. The sync log lists each one.
            status = await _count_failure(db, logs, clinic, event, sync_log, status="needs_attention",
                                          audience=sync_alerts.CLINIC, code=problem.code,
                                          message=f"Some appointments of the clinic's first load could not be copied "
                                                  f"yet. The latest: {problem.message} The clinic's sync log lists "
                                                  "each one.",
                                          subject=f"first_load:{problem.code}", alert_now=True)
        else:
            status = await _count_failure(db, logs, clinic, event, sync_log, status="needs_attention",
                                          audience=sync_alerts.CLINIC, code=problem.code, message=problem.message,
                                          subject=problem.subject or f"event:{event.id}", alert_now=True)
    except Exception as exc:
        await _reload_after_failure(db, clinic, event, sync_log)
        logger.exception("CRM event failed", extra={"clinic_id": str(clinic.id), "event_id": event.event_id})
        if isinstance(exc, SQLAlchemyError):
            # Its text can include the SQL and its values; keep those out of what is stored.
            message = f"Database error ({type(exc).__name__})"
        else:
            message = str(exc) or type(exc).__name__
        status = await _count_failure(db, logs, clinic, event, sync_log, status="retrying",
                                      audience=sync_alerts.INTERNAL, code="app_error", message=message,
                                      subject=type(exc).__name__, alert_now=False)
    else:
        await _after_success(db, clinic, event)
    # Its own step: whatever became of the event, the system answered, so it is reachable.
    if practice is not None and practice.answered and not keys_rejected:
        await _record_practice_answered(db, clinic)
    return status


async def _apply_event(db, logs: AppointmentSyncLogService, clinic: RegisteredClinics, event: InboundEvent,
                       sync_log: AppointmentSyncLog | None, practice, *, first_try: bool) -> str:
    if event.origin == PRACTICE:
        return await _apply_practice_event(db, logs, clinic, event, sync_log, practice, first_try=first_try)
    payload = decode_json_secret(event.payload)
    if not isinstance(payload, dict):
        raise ValueError("Invalid event payload")
    crm = crm_adapter_for(event.crm_type)
    if crm is None:
        raise ValueError(f"No adapter for CRM '{event.crm_type}'")
    change = crm.to_change(payload)  # the CRM's own payload, in the core's words
    log_ctx = {"clinic_id": str(clinic.id), "event_id": change.appointment_ref,
               "contact_ref": fingerprint_value(change.contact_ref)}
    logger.info("CRM event started", extra=log_ctx)
    if _switched_off_since(clinic, event):
        change = await _as_crm_shows_now(clinic, change, system=practice.name)
        if change is None:
            reason = (f"The appointment was deleted in {crm_name(clinic.crm_type)} while the clinic was switched "
                      f"off, so this older change was not sent to {practice.name}")
            logger.info("CRM event skipped; the appointment is gone from the CRM", extra=log_ctx)
            _finish(event, "superseded")
            await _save(db, sync_log, lambda log: logs.mark_superseded(log, reason=reason))
            return "superseded"

    patient = patient_model(
        FName=change.first_name, LName=change.last_name, Gender=change.gender, Address=change.address,
        Birthdate=change.birth_date, WirelessPhone=change.phone, Email=change.email,
    )
    appointments = AppointmentService(db=db, practice=practice, clinic=clinic)
    await appointments.refuse_patient_change(change.appointment_ref, change.contact_ref)  # before any lookup
    patients = PatientService(db, practice, clinic.id)
    resolved = await patients.resolve_patnum(pat=patient, contact_id=change.contact_ref)
    if resolved is None:
        raise ValueError("The contact could not be matched to a patient")
    pat_id, pat_num = resolved

    request = AppointmentRequest(
        date_str=change.date, start_str=change.start_time, end_str=change.end_time, status=change.status,
        calendar_id=change.calendar_ref, event_id=change.appointment_ref, contact_id=change.contact_ref,
        pop_up=change.popup, commslog=change.comm_log, Note=change.note,
        pat_Num=pat_num, clinic_timezone=clinic.clinic_timezone, pat_id=pat_id, broken_kind=change.broken_kind,
        new_patient=patients.added_patient,
    )
    sent_from = _now()  # the dental system's word on this booking comes after this (practice_writes)
    booking = await appointments.book(request, sync_log_service=logs, sync_log=sync_log, received_at=event.received_at)
    if booking is None:
        raise ValueError("The booking returned no result")

    if booking.action == "superseded":
        logger.info("CRM event skipped; a newer change was already sent", extra=log_ctx)
        _finish(event, "superseded")
        await _save(db, sync_log, lambda log: logs.mark_superseded(
            log, reason=f"A newer change to this appointment was already sent to {practice.name}"))
        return "superseded"

    if booking.action == "skipped":
        logger.info("CRM event not booked: the dental system books only appointments that are on", extra=log_ctx)
        _finish(event, "processed")
        await _save(db, sync_log, lambda log: logs.mark_success(
            log, reason=f"Not booked in {practice.name}: it takes only appointments that are on, and the CRM shows "
                        f"this one as {request.status.lower()}", operation="skipped", pat_id=pat_id, billable=False))
        return "processed"

    logger.info("Appointment synced", extra={**log_ctx, "apt_num": booking.apt_num, "action": booking.action})
    appointment_id = await db.scalar(select(Appointments.id).filter_by(clinic_id=clinic.id, event_id=request.event_id).limit(1))
    _finish(event, "processed")
    await _save(db, sync_log, lambda log: logs.mark_success(
        log, reason=f"Created in {practice.name} successfully", operation=booking.action,
        appointment_id=appointment_id, pat_id=pat_id, apt_num=booking.apt_num))
    if practice_writes.writes_later(practice):
        await _expect_write(db, logs, clinic, sync_log, booking, status=request.status, sent_from=sent_from)
    return "processed"


async def _expect_write(db, logs: AppointmentSyncLogService, clinic: RegisteredClinics,
                        sync_log: AppointmentSyncLog | None, booking, *, status: str, sent_from: datetime) -> None:
    """A system that writes later (practice_writes): the log reads Pending until it says it wrote
    it. Its own trouble never undoes the booking, which the system has: the log then reads Synced."""
    try:
        await practice_writes.expect(db, clinic, sync_log, action=booking.action, apt_num=booking.apt_num,
                                     chair=booking.chair, start=booking.start, end=booking.end, status=status,
                                     sent_from=sent_from, logs=logs, before=booking.before)
    except Exception:
        await db.rollback()
        logger.exception("Could not note a write the dental system makes later",
                         extra={"clinic_id": str(clinic.id), "apt_num": booking.apt_num})


async def _as_crm_shows_now(clinic: RegisteredClinics, change: AppointmentChange, *,
                            system: str) -> AppointmentChange | None:
    """A CRM change that waited while the clinic was switched off, as the CRM shows the appointment
    now: its day, times, calendar and status read again (the rest, the contact and the notes, as
    sent). Changes made in the CRM meanwhile were turned away, so the saved copy may be out of date
    (Codex review, 2026-12-09). None when the appointment is no longer in the CRM.

    Now under another contact: stopped for a person (Codex review #4). The saved copy holds the
    old contact's name and birth date, so booking it would put one person's visit under another."""
    crm = crm_name(clinic.crm_type)
    try:
        account = crm_account_for(clinic)
    except CredentialsRejected as exc:
        raise ClinicProblem(CRM_CREDENTIALS, f"The clinic's {crm} key cannot be read, so {crm}'s changes cannot be "
                            f"checked before they go to {system}. Update it on the clinic's settings page.",
                            subject="clinic") from exc
    shown = await call_crm(account.appointment(change.appointment_ref), clinic=clinic, crm_name=crm,
                           operation="read_appointment", refused="a read of an appointment",
                           blocked=f"its changes cannot be checked before they go to {system}")
    if shown is None or shown.deleted:
        return None
    if shown.contact_ref is not None and shown.contact_ref != change.contact_ref:
        raise ClinicProblem(PATIENT_CHANGED, f"{crm} now shows this appointment under a different contact from the "
                            f"one in the change it sent before the clinic was switched off, so FumiSync did not send "
                            f"it to {system}: it never books one person's visit with another person's details. Open "
                            f"the appointment in {crm} and save it again, so its current details are sent.",
                            subject=f"appointment:{hash_lookup(change.appointment_ref)}")
    tz = zone(clinic.clinic_timezone)
    start, end = shown.start.astimezone(tz), shown.end.astimezone(tz)
    return replace(change, date=start.date().isoformat(), start_time=f"{start:%H:%M}", end_time=f"{end:%H:%M}",
                   calendar_ref=shown.calendar_ref, status=shown.status, broken_kind=shown.broken_kind)


async def _apply_practice_event(db, logs: AppointmentSyncLogService, clinic: RegisteredClinics, event: InboundEvent,
                                sync_log: AppointmentSyncLog | None, practice, *, first_try: bool) -> str:
    """A change the dental system sent, for the CRM (crm_appointment_service).

    Only a fresh first try goes by the change as it was saved (_fresh). A change tried before (it
    was retried, or resent from the dead queue), or one that waited, may be out of date by then,
    and the later change that set it right may never have joined the line (it looked like nothing
    to do, or arrived while the clinic was switched off): it goes by the appointment as the system
    shows it now. So does a cancel of a booking FumiSync had cancelled itself and someone made
    active again: FumiSync's own cancel, its message come late, reads the same as a new one
    (practice_writes.cancel_to_read_first; review, 2026-12-17)."""
    reader = practice_events_for(practice_provider(clinic))
    if reader is None:
        raise ValueError(f"No webhook reader for the dental system {practice_provider(clinic)!r}")
    change = reader.to_change(decode_json_secret(event.payload))
    crm = crm_name(clinic.crm_type)
    try:
        account = crm_account_for(clinic)
    except CredentialsRejected as exc:
        # The CRM's key, not the dental system's: the clinic's line is not paused for it.
        raise ClinicProblem(CRM_CREDENTIALS, f"The clinic's {crm} key cannot be read, so {practice.name}'s changes "
                            f"cannot reach {crm}. Update it on the clinic's settings page.", subject="clinic") from exc
    if not first_try or await practice_writes.cancel_to_read_first(db, clinic, change):
        change = reader.as_change(change, await call_practice(
            practice, clinic, practice.appointment(change.appointment_id), operation="read_appointment"))
    log_ctx = {"clinic_id": str(clinic.id), "apt_num": change.appointment_id}
    logger.info("Dental-system event started", extra=log_ctx)
    if await practice_writes.cancelled_to_book_again(db, clinic, change):
        # FumiSync's own cancel, to book again a booking the system did not write (review,
        # 2026-12-16): the CRM's visit is still on. As it joined the line, or as the system shows
        # it when the change's turn came.
        reason = (f"{practice.name} shows this appointment cancelled by FumiSync itself, to book it again once "
                  f"{practice.name} had not written it: nothing changed for {crm}.")
        _finish(event, "superseded")
        await _save(db, sync_log, lambda log: logs.mark_superseded(log, reason=reason))
        return "superseded"
    # The first load runs no CRM automations (owner, 2026-12-08), and looks for a booking the
    # CRM already has before making one.
    result = await CrmAppointmentService(db, clinic, practice, account, crm_name=crm, notify=not event.first_load,
                                         first_load=event.first_load).apply(change, received_at=event.received_at)
    logger.info("Dental-system event done", extra={**log_ctx, "action": result.action})
    if result.action == "superseded":
        _finish(event, "superseded")
        await _save(db, sync_log, lambda log: logs.mark_superseded(log, reason=result.reason))
        return "superseded"
    _finish(event, "processed")
    await _save(db, sync_log, lambda log: logs.mark_success(
        log, reason=result.reason, operation=result.action, appointment_id=result.appointment_id,
        pat_id=result.pat_id, apt_num=change.appointment_id,
        # An appointment we do not sync was not a sync. Nor is the first load's copy (my default,
        # 2026-12-09: setting the clinic up, not a change it made).
        billable=result.action != "skipped" and not event.first_load))
    return "processed"


def _as_clinic_problem(exc: Exception, system: str, *, installed: bool = False) -> ClinicProblem:
    if isinstance(exc, ClinicProblem):
        return exc
    if isinstance(exc, CredentialsRejected):
        return ClinicProblem(PRACTICE_CREDENTIALS, keys_rejected_message(system, installed=installed))
    if isinstance(exc, PatientMatchError):
        return ClinicProblem(PATIENT_MATCH, f"{exc} Check the patient in {system} and in the CRM.")
    return ClinicProblem(PRACTICE_REFUSED, f"{system} refused the request. Check the clinic's chair "
                         "mapping and the appointment details in the CRM.")


# ------------------------------------------------------------------ clinic health

async def _record_practice_answered(db, clinic: RegisteredClinics) -> None:
    if record_practice_answered(clinic):
        await db.commit()
        await _clinic_list_changed(clinic)


async def _keys_rejected(db, logs, clinic: RegisteredClinics, event: InboundEvent, sync_log,
                         problem: ClinicProblem) -> str:
    """Pause the clinic's line: check again every 10 minutes, 5 times, then wait for new keys.

    The clinic is alerted at the first rejection (one email, one notification each); later
    checks only update the alert's message. The event waits without using its retries."""
    next_check = mark_keys_rejected(clinic, reason=problem.message)
    await db.commit()
    await _clinic_list_changed(clinic)
    if next_check is None:
        message = (f"{problem.message} We have stopped trying; the waiting changes go through as soon as "
                   "the new keys are saved.")
    else:
        message = f"{problem.message} We try again every 10 minutes, {KEY_CHECKS} times."
    alert = await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.CLINIC, code=PRACTICE_CREDENTIALS,
                                          message=message, subject="clinic")
    event.alert_id = alert.id
    return await _wait(db, logs, event, sync_log, f"Needs the clinic: {message}", until=None,
                       source=SyncFailureSource.CUSTOMER_CONFIGURATION)


async def crm_keeps_clinic_clock(db, clinic: RegisteredClinics, event: InboundEvent) -> bool:
    """Whether the clinic's CRM still keeps the clinic's clock, so its changes can be sent.

    If not, the line pauses before anything is sent, and the clinic is alerted once; the event
    waits without using its retries, and the CRM is asked again every CLOCK_CHECK_EVERY for as
    long as it takes. Once it agrees, the alert closes and the held changes go in order.
    When the CRM cannot say (slow, down, key refused), its last answer stands: the line moves
    unless it is already held for this."""
    crm = crm_adapter_for(clinic.crm_type)
    if crm is None:
        return True  # no CRM to ask; the event itself fails on this
    connection = clinic.connection(CRM)
    api_key, location = credential(connection, "api_key"), connection.account_ref if connection else None
    await db.commit()  # end the read transaction: nothing waits on the CRM inside one
    crm_timezone = None
    if api_key and location:  # without them the CRM cannot be asked: its last answer stands
        crm_timezone = await crm_clock.crm_timezone(
            crm, api_key=api_key, account_ref=location,
            log_extra={"clinic_id": str(clinic.id), "crm": crm.name, "clinic_timezone": clinic.clinic_timezone})
    if crm_timezone is not None and same_clock(crm_timezone, clinic.clinic_timezone):
        await sync_alerts.resolve_codes(db, clinic, (CRM_TIMEZONE,))
        return True
    if crm_timezone is None:
        held = await sync_alerts.open_alert(db, clinic, CRM_TIMEZONE, "clinic")
        if held is None:
            return True
        message = held.message
    else:
        logger.warning("The CRM keeps another clock than the clinic; the clinic's line is held",
                       extra={"clinic_id": str(clinic.id), "crm_timezone": crm_timezone,
                              "clinic_timezone": clinic.clinic_timezone})
        crm_name, system = crm.display_name, practice_system_name(clinic)
        message = (f"{crm_name} keeps this location's appointment times in {crm_timezone}, but the clinic's "
                   f"timezone is {clinic.clinic_timezone}, so its changes would be booked at the wrong time in "
                   f"{system}. They are held, not lost: set the location's timezone back to "
                   f"{clinic.clinic_timezone} in {crm_name} and they go through within 10 minutes. If the "
                   "clinic's own timezone has changed, change it on the clinic's settings page.")
    clinic.sync_paused_until = _now() + CLOCK_CHECK_EVERY
    await db.commit()
    await _clinic_list_changed(clinic)
    alert = await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.CLINIC, code=CRM_TIMEZONE,
                                          message=message, subject="clinic")
    event.alert_id = alert.id
    await _wait(db, AppointmentSyncLogService(db), event, await _sync_log_for(db, event),
                f"Needs the clinic: {message}", until=None, source=SyncFailureSource.CUSTOMER_CONFIGURATION)
    return False


async def _clinic_list_changed(clinic: RegisteredClinics) -> None:
    if clinic.dso_id:
        await invalidate_dso_clinic_list_cache(dso_id=clinic.dso_id)


# ------------------------------------------------------------------ outcomes

async def _after_success(db, clinic: RegisteredClinics, event: InboundEvent) -> None:
    """The dental system took the event: close what it settles."""
    # The dental system answered this clinic, so outage and credential alerts are over. A change
    # the dental system sent may have needed nothing from it: that closes neither.
    if event.origin != PRACTICE:
        await sync_alerts.resolve_codes(db, clinic, PRACTICE_ANSWERED)
    await sync_alerts.resolve_if_nothing_waits(db, clinic, event.alert_id)
    # Earlier changes to this appointment still retrying, or in the dead queue, are now out of date.
    # Earlier by the line's own order: one that came at the same moment and goes after this one
    # is the newer change, and stays (review, 2026-12-17: it was closed as replaced, and lost).
    logs = AppointmentSyncLogService(db)
    older = (await db.scalars(select(InboundEvent).where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.event_id == event.event_id,
        InboundEvent.processing_status.in_(("retrying", "needs_attention", DEAD)),
        _before_in_line(InboundEvent, event)))).all()
    for stale in older:
        sync_log = await _sync_log_for(db, stale)
        _finish(stale, "superseded", "Replaced by a newer change to this appointment")
        await _save(db, sync_log, lambda log: logs.mark_superseded(
            log, reason="Replaced by a newer change to this appointment, which went through"))
        await sync_alerts.resolve_if_nothing_waits(db, clinic, stale.alert_id)
    if older:
        await sync_alerts.resolve_dead_queue_if_empty(db, clinic)


async def _practice_down(db, logs, clinic: RegisteredClinics, event: InboundEvent, sync_log, error) -> str:
    system = practice_system_name(clinic)
    paused_until = mark_od_unreachable(clinic, reason=str(error))
    await db.commit()
    await _clinic_list_changed(clinic)
    logger.warning("The dental system is not answering; the clinic's line is paused",
                   extra={"clinic_id": str(clinic.id), "system": system, "paused_until": paused_until.isoformat()})
    if unreachable_too_long(clinic, _now()):
        # Clinic staff read this, so it is in the clinic's own time.
        since = format_local(clinic.od_health_changed_at, clinic.clinic_timezone)
        await sync_alerts.raise_alert(
            db, clinic, audience=sync_alerts.CLINIC, code=PRACTICE_UNREACHABLE, subject="clinic",
            message=f"{system} has not answered since {since}. Check that the clinic's "
                    f"{system} server is running and reachable.")
    return await _wait(db, logs, event, sync_log, f"Waiting for {system} to answer again", until=None)


async def _practice_busy(db, logs, clinic: RegisteredClinics, event: InboundEvent, sync_log,
                         error: ProviderBusy) -> str:
    """The dental system asked FumiSync to slow down, or its database's pace had no free turn: the
    clinic's whole line waits as long as it asked, then goes on in order. Not an outage: no retry
    is used, nobody is alerted, and the clinic's health is left as it is."""
    system = practice_system_name(clinic)
    asked = timedelta(seconds=error.retry_after) if error.retry_after is not None else BUSY_WAIT
    until = _now() + min(max(asked, BUSY_WAIT_AT_LEAST), BUSY_WAIT_AT_MOST)
    if clinic.sync_paused_until is None or as_utc(clinic.sync_paused_until) < until:
        clinic.sync_paused_until = until
    logger.info("The dental system is busy; the clinic's line waits",
                extra={"clinic_id": str(clinic.id), "system": system, "until": until.isoformat(), "reason": str(error)})
    return await _wait(db, logs, event, sync_log, f"Waiting its turn with {system}; it goes in a moment", until=None)


async def _count_failure(db, logs, clinic: RegisteredClinics, event: InboundEvent, sync_log, *, status: str,
                         audience: str, code: str, message: str, subject: str, alert_now: bool) -> str:
    """A failed attempt that counts: retry on the RETRY_AFTER schedule, then the dead queue.

    alert_now: raise the alert at the first failure (clinic problems, outcomes a person must
    settle). Our own errors are only logged until they reach the dead queue."""
    event.attempt_count += 1
    if alert_now:
        alert = await sync_alerts.raise_alert(db, clinic, audience=audience, code=code, message=message, subject=subject)
        event.alert_id = alert.id
    if event.attempt_count > MAX_RETRIES:
        return await _dead(db, logs, clinic, event, sync_log, audience=audience, message=message)
    event.processing_status = status
    event.failure_reason = message
    event.next_attempt_at = _now() + RETRY_AFTER[event.attempt_count - 1]
    retries_left = MAX_RETRIES - event.attempt_count + 1
    if audience == sync_alerts.CLINIC:
        reason, source = f"Needs the clinic: {message}", SyncFailureSource.CUSTOMER_CONFIGURATION
    else:
        # The details are for our team; clinics see only that we are on it.
        reason, source = "Something went wrong on our side; retrying", SyncFailureSource.INTERNAL
    await _save(db, sync_log, lambda log: logs.mark_failure(
        log, reason=f"{reason} ({retries_left} retries left)", should_retry=True, operation=None, failure_source=source))
    return status


async def _dead(db, logs, clinic: RegisteredClinics, event: InboundEvent, sync_log, *, audience: str,
                message: str) -> str:
    """Stop retrying: the event is kept in the dead queue and our team is alerted.

    The alert comes first. Should the worker stop before the event and its log are saved, the
    event is tried once more and comes back here under the same alert; the other order could
    leave an event in the dead queue that nobody was told about."""
    alert = await sync_alerts.raise_alert(
        db, clinic, audience=sync_alerts.INTERNAL, code=sync_alerts.DEAD_QUEUE, subject="clinic",
        message=f"CRM changes stopped after {MAX_RETRIES} retries and wait in the dead queue. Fix the cause, then "
                f"resend them: python -m tools.sync_line replay --clinic {clinic.id} --by <your name>")
    if event.alert_id is None:
        event.alert_id = alert.id  # a clinic problem keeps its own alert open for the clinic instead
    _finish(event, DEAD, f"Stopped after {MAX_RETRIES} retries: {message}")
    if audience == sync_alerts.CLINIC:
        reason, source = f"Stopped after {MAX_RETRIES} retries. Needs the clinic: {message}", \
            SyncFailureSource.CUSTOMER_CONFIGURATION
    else:
        reason, source = f"Stopped after {MAX_RETRIES} retries; our team has been alerted", SyncFailureSource.INTERNAL
    await _save(db, sync_log, lambda log: logs.mark_failure(
        log, reason=reason, should_retry=False, operation=None, failure_source=source))
    logger.error("CRM event moved to the dead queue", extra={"clinic_id": str(clinic.id), "event_id": event.event_id,
                                                            "reason": message})
    return DEAD


def _finish(event: InboundEvent, status: str, reason: str | None = None) -> None:
    """Close the event (processed, superseded, dead). Not committed: _save commits it with its log."""
    event.processing_status = status
    event.failure_reason = reason
    event.next_attempt_at = None
    event.processed_at = _now()


async def _save(db, sync_log, write_log) -> None:
    """Commit the event's new status in one commit with its sync log's. write_log(sync_log) is
    an AppointmentSyncLogService writer: each one commits the whole session, then publishes.
    Without a log, a plain commit.

    Never one commit for the event and another for its log: a worker stopping between them
    would leave a finished event whose log says it is still running (and is never billed, or
    is billed for a failure since replaced), because a finished event is never picked again."""
    if sync_log is None:
        await db.commit()
    else:
        await write_log(sync_log)


async def _wait(db, logs, event: InboundEvent, sync_log, reason: str, *, until: datetime | None,
                source: SyncFailureSource = SyncFailureSource.OPEN_DENTAL) -> str:
    # Not a failed attempt: attempt_count stays as it is. until=None: the clinic's pause decides.
    event.processing_status = "waiting"
    event.failure_reason = reason
    event.next_attempt_at = until
    await _save(db, sync_log, lambda log: logs.mark_waiting(log, reason=reason, failure_source=source))
    return "waiting"


async def _reload_after_failure(db, *rows) -> None:
    # A failed call may have rolled the session back, which expires every loaded row;
    # reading an expired row in an async session fails, so reload them first.
    await db.rollback()
    await reload_expired(db, *(row for row in rows if row is not None))


async def _sync_log_for(db, event: InboundEvent) -> AppointmentSyncLog | None:
    if event.sync_log_id:
        sync_log = await db.get(AppointmentSyncLog, event.sync_log_id)
        if sync_log:
            return sync_log
    # Events saved before inbound_events.sync_log_id existed.
    return await db.scalar(select(AppointmentSyncLog).filter_by(inbound_event_id=event.id).limit(1))
