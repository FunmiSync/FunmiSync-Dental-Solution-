"""Accept CRM webhooks: record the event, create its sync log, and queue the job.

Postgres alone decides whether a webhook is accepted, so it is saved while Redis is down
(Redis only rings the doorbell afterwards). A webhook is a duplicate when it is the
appointment's latest change again (a CRM retry) and a copy of it came in the last
DUPLICATE_WINDOW_SECONDS. The same payload after a different change (09:00, then 10:00, then
09:00 again) is a new change, whenever it comes.

The CRM sends no delivery id or version, so a retry of an old delivery that comes only after a
newer change looks like that change being undone, and is taken as one. It needs our first
answer to have failed and the appointment to change before the CRM retries."""
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.cache.dso_clinic_page_cache import invalidate_dso_clinic_list_cache
from app.infrastructure import line_queue
from app.infrastructure.database import reload_expired
from app.integrations.crm.ports import AppointmentChange
from app.integrations.crm.registry import crm_adapter_for
from app.models.entities import AppointmentSyncLog, ClinicIntegrations, InboundEvent, RegisteredClinics, SyncDirection
from app.security.encryption import decode_secret, encrypt_json_secret, encrypt_secret
from app.security.webhook_secret import WEBHOOK_SECRET_HEADER
from app.services import sync_alerts
from app.services.audit_logs import person, record_event
from app.services.clinic_connections import CRM
from app.services.appointment_sync_log_helper import AppointmentSyncLogService, SyncLogInput
from app.services.clinic_health import mark_webhook_auth_failed, reset_webhook_failure_after_success
from app.services.errors import Conflict, NotFound, OperationFailed, PermissionDenied

logger = logging.getLogger(__name__)

DUPLICATE_WINDOW_SECONDS = 300  # a resend of the latest change this soon after a copy is a duplicate
# The team's notice, after a rotation, to paste the new webhook secret into the CRM; open until
# the CRM sends it (services.clinic_settings.rotate_webhook_secret, secret_accepted).
WEBHOOK_SECRET_CHANGED = "webhook_secret_changed"


async def get_webhook_clinic(db: AsyncSession, *, clinic_id: UUID, crm_type: str) -> RegisteredClinics:
    logger.info("Webhook received", extra={"clinic_id": str(clinic_id), "crm_type": crm_type})
    clinic = await db.scalar(select(RegisteredClinics).filter_by(id=clinic_id).limit(1))
    if not clinic:
        logger.warning("Webhook for unknown clinic", extra={"clinic_id": str(clinic_id), "crm_type": crm_type})
        raise NotFound("clinic not found wrong webhook url ")

    if clinic.crm_type.lower() != crm_type.lower():
        raise PermissionDenied("incorrect webhook url")
    return clinic


async def record_webhook_auth_failure(db: AsyncSession, clinic: RegisteredClinics, *, crm_type: str) -> None:
    """Count a failed secret check so clinic health can flag a misconfigured CRM."""
    log_ctx = {"clinic_id": str(clinic.id), "crm_type": crm_type}
    logger.warning("Webhook secret validation failed", extra=log_ctx)
    mark_webhook_auth_failed(clinic)
    try:
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception("Failed to persist webhook auth failure state", extra=log_ctx)
        raise OperationFailed("Unable to update webhook failure state") from exc
    if clinic.dso_id:
        await invalidate_dso_clinic_list_cache(dso_id=clinic.dso_id)


def stored_webhook_secret(clinic: RegisteredClinics) -> str | None:
    """The clinic's webhook secret as saved (encrypted); None when it has none. Only this one
    works: a rotation stops the old one at once."""
    connection = clinic.connection(CRM)
    return connection.webhook_secret if connection is not None else None


async def secret_accepted(db: AsyncSession, clinic: RegisteredClinics, checked_against: str | None) -> None:
    """A webhook got in with checked_against: the clinic's secret as saved (encrypted) when the
    webhook arrived. If that is still the clinic's secret, the CRM has the newest one, so the
    team's notice to paste it closes. Checked in the statement that closes it: a webhook let in
    just before a rotation must not close the notice about the newer secret, which the CRM does
    not have yet (Codex, 2026-12-06). A failure here never refuses the webhook (the next one
    tries again)."""
    try:
        await sync_alerts.resolve_code_while(db, clinic, WEBHOOK_SECRET_CHANGED, exists().where(
            ClinicIntegrations.clinic_id == clinic.id, ClinicIntegrations.kind == CRM,
            ClinicIntegrations.webhook_secret == checked_against))
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Could not close the webhook secret notice", extra={"clinic_id": str(clinic.id)})
        await reload_expired(db, clinic)


async def accept_webhook_event(db: AsyncSession, clinic: RegisteredClinics, *, crm_type: str, payload: dict) -> dict:
    logger.info("Webhook secret validation succeeded", extra={"clinic_id": str(clinic.id), "crm_type": crm_type})

    if clinic.is_disabled:
        raise PermissionDenied("Clinic is disabled")

    change = crm_adapter_for(crm_type).to_change(payload)  # the payload in the core's words
    log_ctx = {"clinic_id": str(clinic.id), "crm_type": crm_type, "event_id": change.appointment_ref}

    try:
        event, sync_log = await _accept(db, clinic, crm_type=crm_type, payload=payload, change=change)
    except Conflict:
        await db.rollback()
        logger.info("Webhook is a resend of the change just accepted", extra=log_ctx)
        raise
    except Exception as exc:
        # Nothing was saved, so the CRM's own retry of this webhook is accepted.
        await db.rollback()
        logger.exception("Failed to accept inbound webhook event", extra=log_ctx)
        raise OperationFailed("Unable to accept webhook event") from exc
    if clinic.dso_id:
        await invalidate_dso_clinic_list_cache(dso_id=clinic.dso_id)
    await AppointmentSyncLogService(db).publish_change(sync_log)

    job_id = await _ring_doorbell(clinic, event, log_ctx=log_ctx)
    return {
        "status": 202,
        "job_id": job_id,
        "message": "Webhook queued successfully",
        "clinic": clinic.id,
        "crm_type": crm_type,
    }


async def show_webhook_config(db, clinic: RegisteredClinics, *, viewer) -> dict:
    """The webhook's address and secret, for pasting into the CRM. The secret is shown in
    full, so who saw it is written to the clinic's log."""
    config = webhook_config_for(clinic)
    record_event(db, by=person(viewer), action="webhook_secret_viewed", category="settings",
                 summary="Viewed the webhook secret", clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await db.commit()
    return config


def webhook_config_for(clinic: RegisteredClinics) -> dict:
    stored = stored_webhook_secret(clinic)
    header_value = decode_secret(stored) if stored else None
    if header_value is None:
        logger.error("Webhook secret could not be decoded", extra={"clinic_id": str(clinic.id)})
        raise OperationFailed("Webhook secret could not be decoded")
    return {
        "webhook_url": webhook_url(clinic),
        "header_name": WEBHOOK_SECRET_HEADER,
        "header_value": header_value,
    }


def webhook_url(clinic: RegisteredClinics) -> str:
    """Where the clinic's CRM workflow sends its webhooks."""
    return f"{settings.backend_base_url}/webhook/{clinic.crm_type}/{clinic.id}"


# ------------------------------------------------------------- pipeline

async def _accept(db: AsyncSession, clinic: RegisteredClinics, *, crm_type: str, payload: dict,
                  change: AppointmentChange) -> tuple[InboundEvent, AppointmentSyncLog]:
    """Save the event, its sync log and its place in the line in one commit: all or nothing.

    The event keeps the CRM's payload as it was sent (its adapter reads it again when its
    turn comes); the sync log keeps no copy. A resend of the appointment's latest change
    shares that change's log (appointment_sync_log_helper.FOLLOWS), unless a copy came in the
    last DUPLICATE_WINDOW_SECONDS: then it is a duplicate (Conflict), and nothing is saved. If
    an identical webhook creates the log at this very moment, the unique change key stops the
    second insert, and the second attempt finds the first's copy: a duplicate."""
    logs = AppointmentSyncLogService(db)
    for attempt in range(2):
        reset_webhook_failure_after_success(clinic)  # the secret was right: part of this same commit
        event = InboundEvent(id=uuid4(), clinic_id=clinic.id, crm_type=crm_type, event_id=change.appointment_ref,
                             contact_id=encrypt_secret(change.contact_ref), payload=encrypt_json_secret(payload),
                             processing_status="queued", job_id=str(uuid4()))
        sync_input = SyncLogInput(
            clinic_id=clinic.id, inbound_event_id=event.id, pat_id=None, appointment_id=None,
            contact_id=change.contact_ref, event_id=change.appointment_ref, apt_num=None,
            patient_name=change.patient_name or None, date_str=change.date, start_str=change.start_time,
            end_str=change.end_time, appointment_status=change.status, direction=SyncDirection.CRM_TO_OD,
            payload=payload,
        )
        sync_log = await logs.find_sync_log(sync_input)
        if sync_log is not None and await copy_came_lately(db, clinic, sync_log):
            raise Conflict("Duplicate Webhook")
        if sync_log is None:
            sync_log = logs.build_sync_log(sync_input, change_key=await logs.free_change_key(sync_input))
            db.add(sync_log)
        event.sync_log_id = sync_log.id
        db.add(event)
        try:
            await db.commit()
            return event, sync_log
        except IntegrityError:
            # A rollback expires every loaded row; reading the clinic again would fail in an
            # async session (MissingGreenlet), so reload it before the second attempt.
            await db.rollback()
            await reload_expired(db, clinic)
            if attempt:
                raise
    raise AssertionError("unreachable")


async def copy_came_lately(db: AsyncSession, clinic: RegisteredClinics, sync_log: AppointmentSyncLog) -> bool:
    """A copy of this change (the appointment's latest) was saved in the duplicate window.
    Reads only the clinic's last few minutes of events (ix_inbound_events_clinic_received_at)."""
    since = datetime.now(timezone.utc) - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)
    return bool(await db.scalar(select(exists().where(
        InboundEvent.clinic_id == clinic.id, InboundEvent.received_at >= since,
        InboundEvent.sync_log_id == sync_log.id))))


async def _ring_doorbell(clinic: RegisteredClinics, event: InboundEvent, *, log_ctx: dict) -> str:
    """Queue a job for the clinic's line. The event is already safe in Postgres; the job
    only wakes a worker for this clinic, so a lost or repeated job cannot lose or double it.

    If the job cannot be queued, the event stays in the line as it is: it was accepted, so
    the CRM is told so, and a resend within the duplicate window is still a duplicate.
    The clinic's next job or the recovery sweep (clinic_line.wake_waiting_clinics, run by
    `tools.sync_line wake`) picks it up in its place, oldest first."""
    log_ctx = {**log_ctx, "job_id": event.job_id}
    try:
        await line_queue.queue_clinic(clinic.id, job_id=event.job_id)
    except Exception:
        logger.exception("Could not queue a job for the clinic's line; the event waits in it for the next job "
                         "or the recovery sweep", extra=log_ctx)
    return event.job_id
