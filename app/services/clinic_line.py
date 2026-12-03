"""Each clinic's line of CRM events: which event goes next, and what each outcome means.

Postgres holds the line: the webhook saves every event in inbound_events as "queued"
and rings the clinic's doorbell (app.infrastructure.line_queue). A worker then takes the
clinic's lock and calls take_turn, which works through the clinic's waiting events,
oldest first. This module is the rules; the worker only supplies a session and the lock.

No event is dropped, whatever its age. One that does not go through yet:
- The CRM keeps another clock than the clinic: asked once a turn, before anything is sent,
  because a change read on the wrong clock is booked hours off. The clinic's line pauses and
  the clinic is alerted; it is asked again every 10 minutes for as long as it takes, and this
  never counts as a retry.
- The dental system does not answer: the clinic's line pauses and tries again (2, 5, then
  15 minutes apart) for as long as it takes; this never counts as a retry. After an hour
  the clinic is alerted.
- A timed-out booking whose outcome is not settled: the event waits and is looked at
  again shortly (it settles within PRACTICE_NOT_DONE_AFTER); not counted either.
- Anything else, ours or the clinic's (rejected API keys, chair mapping, patient match,
  no free slot, a request the system refuses, an outcome a person must settle): retried
  after 1 minute, 5 minutes, 30 minutes, 2 hours and 6 hours. A clinic problem alerts the
  clinic at the first failure (sync_alerts). If the fifth retry fails too, the event goes
  to the dead queue ("dead"): kept, never sent again on its own, and our team is alerted.
  `tools.sync_line replay` resends it once the cause is fixed.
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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import exists, func, or_, select, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from app.domain.errors import CredentialsRejected, ProviderUnavailable, RequestRefused
from app.domain.operations import OutcomeNotKnownYet, ReconciliationRequired
from app.infrastructure import line_queue
from app.infrastructure.cache.dso_clinic_page_cache import invalidate_dso_clinic_list_cache
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.infrastructure.database import reload_expired
from app.integrations.crm.registry import crm_adapter_for
from app.integrations.practice.registry import practice_system_for, practice_system_name
from app.models.entities import AppointmentSyncLog, Appointments, InboundEvent, RegisteredClinics, SyncFailureSource
from app.schemas.api import AppointmentRequest, patient_model
from app.security.encryption import decode_json_secret, fingerprint_value
from app.services.clinic_connections import CRM, credential
from app.services import crm_clock, sync_alerts
from app.services.appointment_service import (
    PATIENT_MATCH, PRACTICE_CREDENTIALS, PRACTICE_REFUSED, PRACTICE_UNREACHABLE,
    AppointmentService, ClinicProblem, CustomerConfigurationSyncError, PracticeSyncError,
)
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from app.services.audit_logs import Actor, record_audit, record_event, support
from app.services.clinic_time import format_local, same_clock
from app.services.clinic_health import (
    KEY_CHECKS, KEYS_REJECTED, AnswerTracker, as_utc, clear_keys_rejected, mark_keys_rejected,
    mark_od_unreachable, opendental_paused_until, record_practice_answered, unreachable_too_long,
    waiting_for_new_keys,
)
from app.services.patient_creation import PatientMatchError, PatientService

logger = logging.getLogger(__name__)

WAITING = ("queued", "waiting", "retrying", "needs_attention", "processing")  # "processing": its worker died
DEAD = "dead"  # stopped after MAX_RETRIES retries; kept until tools.sync_line replay resends it
DONE = ("processed", "superseded")
# Short waits keep a later change to the same appointment behind them; long ones do not.
HOLDS_LATER_CHANGES = ("queued", "waiting", "processing")
BATCH_SIZE = 20             # events per turn, then other clinics get the worker
# Waits before each retry; after the last one fails, the event goes to the dead queue.
RETRY_AFTER = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30),
               timedelta(hours=2), timedelta(hours=6))
MAX_RETRIES = len(RETRY_AFTER)
LOOK_AGAIN_SOON = timedelta(minutes=2)    # a timed-out booking the system may still show
CRM_TIMEZONE = "crm_timezone"             # the alert: the CRM keeps another clock than the clinic
CLOCK_CHECK_EVERY = timedelta(minutes=10)  # how often a line held for it asks the CRM again

# The kinds of failure, whichever dental system it is (app.domain.errors).
PRACTICE_DOWN = (CircuitBreakerOpenError, PracticeSyncError, ProviderUnavailable)
CLINIC_SIDE = (CustomerConfigurationSyncError, CredentialsRejected, RequestRefused)
# Alerts that close as soon as the dental system answers this clinic again.
PRACTICE_ANSWERED = (PRACTICE_CREDENTIALS, PRACTICE_UNREACHABLE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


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
    the clinic is disabled (its events wait until it is enabled again)."""
    if clinic.is_disabled or opendental_paused_until(clinic, at) or waiting_for_new_keys(clinic):
        return None
    earlier = aliased(InboundEvent)
    behind_an_earlier_one = exists().where(
        earlier.clinic_id == InboundEvent.clinic_id,
        earlier.event_id == InboundEvent.event_id,  # the same CRM appointment
        earlier.processing_status.in_(HOLDS_LATER_CHANGES),
        tuple_(earlier.received_at, earlier.id) < tuple_(InboundEvent.received_at, InboundEvent.id),
    )
    return await db.scalar(
        select(InboundEvent)
        .where(InboundEvent.clinic_id == clinic.id, InboundEvent.processing_status.in_(WAITING),
               or_(InboundEvent.next_attempt_at.is_(None), InboundEvent.next_attempt_at <= at),
               ~behind_an_earlier_one)
        .order_by(InboundEvent.received_at, InboundEvent.id).limit(1)
        .execution_options(populate_existing=True)
    )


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


async def wake_waiting_clinics(db) -> list[UUID]:
    """Ring every clinic with work that is due now: the safety net for a lost job.

    Skipped: disabled clinics (their events wait until the clinic is enabled again), paused
    lines, and events whose next try is still to come. Their own delayed job rings them on
    time, and if that job was lost this sweep picks them up as soon as they are due."""
    at = _now()
    clinic_ids = list((await db.scalars(
        select(InboundEvent.clinic_id).join(RegisteredClinics, RegisteredClinics.id == InboundEvent.clinic_id)
        .where(InboundEvent.processing_status.in_(WAITING), RegisteredClinics.is_disabled.is_(False),
               or_(InboundEvent.next_attempt_at.is_(None), InboundEvent.next_attempt_at <= at),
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
    clear_keys_rejected(clinic)
    record_event(db, by=by, action="practice_keys_resumed", category="support" if by.kind == "support" else "settings",
                 summary="Restarted syncing after new OpenDental keys", clinic_id=clinic.id, entity_type="clinic",
                 entity_id=clinic.id)
    await db.commit()
    await _clinic_list_changed(clinic)
    await line_queue.wake_clinic(clinic_id)
    return True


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
    for event in events:
        event.processing_status = "queued"
        event.attempt_count = 0
        event.next_attempt_at = None
        event.failure_reason = None
        event.processed_at = None
        record_audit(db, clinic_id=event.clinic_id, entity_type="inbound_event", entity_id=event.id,
                     action="replayed_from_dead_queue", source="tools", details={"by": by})
        await _save(db, await _sync_log_for(db, event), lambda log: logs.mark_waiting(
            log, reason=f"Resent by our team ({by})", failure_source=SyncFailureSource.NONE))
    for clinic_id_, count in Counter(event.clinic_id for event in events).items():
        changes = "change" if count == 1 else "changes"
        record_event(db, by=support(by), action="changes_resent", category="support",
                     summary=f"Resent {count} failed {changes} to OpenDental", clinic_id=clinic_id_,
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
    event.processing_status = "processing"
    event.next_attempt_at = None
    await _save(db, sync_log, logs.mark_processing)

    system = practice_system_name(clinic)
    practice = None
    keys_rejected = False
    try:
        practice = AnswerTracker(practice_system_for(clinic))
        status = await _apply_event(db, logs, clinic, event, sync_log, practice)
    except OutcomeNotKnownYet as exc:
        await _reload_after_failure(db, clinic, event, sync_log)
        status = await _wait(db, logs, event, sync_log, str(exc), until=_now() + LOOK_AGAIN_SOON)
    except ReconciliationRequired as exc:
        # Several matching records in the dental system: a person picks one with tools.stuck_operations.
        # The event keeps later changes behind it, because a create may already exist.
        await _reload_after_failure(db, clinic, event, sync_log)
        status = await _count_failure(db, logs, clinic, event, sync_log, status="waiting",
                                      audience=sync_alerts.INTERNAL, code="outcome_unclear",
                                      subject=f"event:{event.id}", alert_now=True,
                                      message=f"Check {system} with tools.stuck_operations: {exc}")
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
        problem = _as_clinic_problem(exc, system)
        logger.warning("CRM event needs the clinic", extra={"clinic_id": str(clinic.id), "problem": problem.code})
        if problem.code == PRACTICE_CREDENTIALS:
            # Retrying cannot fix wrong keys, so this uses none of the event's retries.
            keys_rejected = True
            status = await _keys_rejected(db, logs, clinic, event, sync_log, problem)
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
                       sync_log: AppointmentSyncLog | None, practice) -> str:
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

    patient = patient_model(
        FName=change.first_name, LName=change.last_name, Gender=change.gender, Address=change.address,
        Birthdate=change.birth_date, WirelessPhone=change.phone, Email=change.email,
    )
    appointments = AppointmentService(db=db, practice=practice, clinic=clinic)
    await appointments.refuse_patient_change(change.appointment_ref, change.contact_ref)  # before any lookup
    resolved = await PatientService(db, practice, clinic.id).resolve_patnum(pat=patient, contact_id=change.contact_ref)
    if resolved is None:
        raise ValueError("The contact could not be matched to a patient")
    pat_id, pat_num = resolved

    request = AppointmentRequest(
        date_str=change.date, start_str=change.start_time, end_str=change.end_time, status=change.status,
        calendar_id=change.calendar_ref, event_id=change.appointment_ref, contact_id=change.contact_ref,
        pop_up=change.popup, commslog=change.comm_log, Note=change.note,
        pat_Num=pat_num, clinic_timezone=clinic.clinic_timezone, pat_id=pat_id,
    )
    booking = await appointments.book(request, sync_log_service=logs, sync_log=sync_log, received_at=event.received_at)
    if booking is None:
        raise ValueError("The booking returned no result")

    if booking.action == "superseded":
        logger.info("CRM event skipped; a newer change was already sent", extra=log_ctx)
        _finish(event, "superseded")
        await _save(db, sync_log, lambda log: logs.mark_superseded(
            log, reason=f"A newer change to this appointment was already sent to {practice.name}"))
        return "superseded"

    logger.info("Appointment synced", extra={**log_ctx, "apt_num": booking.apt_num, "action": booking.action})
    appointment_id = await db.scalar(select(Appointments.id).filter_by(clinic_id=clinic.id, event_id=request.event_id).limit(1))
    _finish(event, "processed")
    await _save(db, sync_log, lambda log: logs.mark_success(
        log, reason=f"Created in {practice.name} successfully", operation=booking.action,
        appointment_id=appointment_id, pat_id=pat_id, apt_num=booking.apt_num))
    return "processed"


def _as_clinic_problem(exc: Exception, system: str) -> ClinicProblem:
    if isinstance(exc, ClinicProblem):
        return exc
    if isinstance(exc, CredentialsRejected):
        return ClinicProblem(PRACTICE_CREDENTIALS, f"{system} rejected the clinic's API keys. "
                             f"Update the clinic's {system} keys.")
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
    # The dental system answered this clinic, so outage and credential alerts are over.
    await sync_alerts.resolve_codes(db, clinic, PRACTICE_ANSWERED)
    await sync_alerts.resolve_if_nothing_waits(db, clinic, event.alert_id)
    # Earlier changes to this appointment still retrying, or in the dead queue, are now out of date.
    logs = AppointmentSyncLogService(db)
    older = (await db.scalars(select(InboundEvent).where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.event_id == event.event_id,
        InboundEvent.processing_status.in_(("retrying", "needs_attention", DEAD)),
        InboundEvent.received_at <= event.received_at, InboundEvent.id != event.id))).all()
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
