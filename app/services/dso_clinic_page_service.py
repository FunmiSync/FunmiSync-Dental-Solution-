from app.services.audit_logs import person_by_id, record_event
from datetime import datetime, timedelta, timezone
from uuid import UUID
from app.security.encryption import decode_secret
from app.services.errors import NotFound, OperationFailed
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.exc import  SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.entities import AppointmentSyncLog, RegisteredClinics, SyncStatus, RoleAssignment, ScopeType, RoleType
from app.schemas.api import dso_clinic_actions_out, dso_clinic_disabled_out, dso_clinic_summary_Out, dso_clinic_list_out, dso_clinic_row_out
from app.infrastructure.cache.dso_clinic_page_cache import DSO_CLINIC_LIST_TTL_SECONDS, dso_clinic_list_cache_Key, dso_clinic_list_scope, invalidate_dso_clinic_list_cache
from app.infrastructure.cache.versioned import cached
from app.security.rbac import get_dso_role
from app.services.clinic_health import unreachable_too_long
from app.services.clinic_connections import CRM, PRACTICE, is_complete
from app.services.clinic_time import format_local, on_local_days
from app.services.sync_alerts import open_clinic_alerts
import logging

logger = logging.getLogger(__name__)

WEBHOOK_FAILURE_THRESHOLD = 3
WEBHOOK_FAILURE_WINDOW = timedelta(hours=1)

def clinic_status(clinic: RegisteredClinics) -> str:
    if clinic.is_disabled:
        return "disabled"
    return "active"

def is_missing_or_bad_secret(value: str | None)-> bool:
    if not value:
        return True
    
    try:
        decoded = decode_secret(value)
    except Exception:
        return True

    return not bool(decoded)

def has_invalid_clinic_config(clinic: RegisteredClinics) -> bool:
    """Something sync needs is missing or cannot be read: the dental system's keys, the CRM's
    key and location, the webhook secret, or the chair map."""
    if not clinic.crm_type or not clinic.operatory_calendar_map:
        return True
    crm = clinic.connection(CRM)
    if not is_complete(clinic.connection(PRACTICE)) or not is_complete(crm) or not crm.account_ref:
        return True
    return is_missing_or_bad_secret(crm.webhook_secret)

def has_recent_webhook_auth_problem(clinic: RegisteredClinics, now: datetime) -> bool:
    if clinic.last_webhook_auth_failed_at is None:
        return False

    if clinic.webhook_auth_failure_count < WEBHOOK_FAILURE_THRESHOLD:
        return False

    return (now - clinic.last_webhook_auth_failed_at) <= WEBHOOK_FAILURE_WINDOW


def clinic_attention_reason(clinic: RegisteredClinics, now: datetime,
                            open_alerts: tuple[int, str] | None = None) -> str | None:
    """open_alerts: (number of open clinic sync alerts, the oldest one's message)."""
    if has_invalid_clinic_config(clinic):
        return "Clinic settings are incomplete"

    if clinic.od_health_status == "auth_failed":
        return clinic.od_health_reason or "OpenDental credentials failed"

    if unreachable_too_long(clinic, now):
        # The clinic's CRM changes are kept and sent once OpenDental answers again.
        return f"OpenDental has not answered since {format_local(clinic.od_health_changed_at, clinic.clinic_timezone)}"

    if clinic.crm_health_status == "auth_failed":
        return clinic.crm_health_reason or "CRM credentials failed"

    if has_recent_webhook_auth_problem(clinic, now):
        return "Webhook header validation failed"

    if open_alerts:
        count, oldest = open_alerts
        return oldest if count == 1 else f"{count} problems are holding CRM changes back. Oldest: {oldest}"

    return None


def build_row_actions(
        *,
        dso_role: RoleAssignment | None,
        clinic_role: RoleAssignment | None,
)-> dso_clinic_actions_out:
    is_dso_admin_or_manager = (
        dso_role is not None and dso_role.role in {RoleType.ADMIN, RoleType.MANAGER} 
        )

    has_clinic_access = clinic_role is not None
    has_clinic_manage = (
        clinic_role is not None and clinic_role.role in {RoleType.ADMIN, RoleType.MANAGER}
    )


    return dso_clinic_actions_out(
        can_view= has_clinic_access,
        can_edit= has_clinic_manage,
        can_disable= is_dso_admin_or_manager
    )


async def build_dso_clinic_list(
    db: AsyncSession,
    *,
    dso_id:UUID,
    user_id:UUID,
    search: str | None,
    status_filter: str | None,
    limit:int,
    offset: int
) -> dso_clinic_list_out:
    cache_key = dso_clinic_list_cache_Key(
        dso_id=dso_id,
        user_id=user_id,
        search=search,
        status_filter= status_filter,
        limit=limit,
        offset=offset
    )

    async def build() -> dict:
        page = await _build_dso_clinic_list(db, dso_id=dso_id, user_id=user_id, search=search,
                                            status_filter=status_filter, limit=limit, offset=offset)
        return page.model_dump(mode="json")

    return dso_clinic_list_out(**await cached(dso_clinic_list_scope(dso_id), cache_key, DSO_CLINIC_LIST_TTL_SECONDS, build))


async def _build_dso_clinic_list(db: AsyncSession, *, dso_id: UUID, user_id: UUID, search: str | None,
                                 status_filter: str | None, limit: int, offset: int) -> dso_clinic_list_out:
    """One page of the DSO's clinics, and the summary of every clinic the filters match.

    The summary counts each matching clinic's attention reason, and those rules run in
    Python (they decrypt the stored keys and compare times), so every matching clinic row
    is read. Everything else (last sync time, roles, the rows themselves) is read and built
    for the requested page only."""
    log_ctx = {"dso_id": str(dso_id), "user_id": str(user_id), "has_search": bool(search),
               "status_filter": status_filter, "limit": limit, "offset": offset}
    logger.info("Building DSO clinic page", extra=log_ctx)
    now = datetime.now(timezone.utc)

    matching = (await db.scalars(_clinics_matching(dso_id, search))).all()
    shown = [clinic for clinic in matching if not status_filter or clinic_status(clinic) == status_filter]
    alerts_by_clinic = await open_clinic_alerts(db, [clinic.id for clinic in shown])
    attention = {clinic.id: clinic_attention_reason(clinic, now, alerts_by_clinic.get(clinic.id)) for clinic in shown}
    synced_today = await _synced_today(db, shown)

    page = shown[offset: offset + limit]
    last_sync = await _last_sync_at(db, [clinic.id for clinic in page])
    dso_role = await get_dso_role(db, user_id, dso_id)
    clinic_roles = await _clinic_roles(db, user_id, [clinic.id for clinic in page])
    items = [
        dso_clinic_row_out(
            id=clinic.id,
            clinic_name=clinic.clinic_name,
            clinic_number=clinic.clinic_number,
            clinic_timezone=clinic.clinic_timezone,
            synced_today=synced_today.get(clinic.id, 0),
            last_sync_at=last_sync.get(clinic.id),
            status=clinic_status(clinic),
            needs_attention=attention[clinic.id] is not None,
            attention_reason=attention[clinic.id],
            disabled_at=clinic.disabled_at,
            actions=build_row_actions(dso_role=dso_role, clinic_role=clinic_roles.get(clinic.id)),
        )
        for clinic in page
    ]

    response = dso_clinic_list_out(
        generated_at=now,
        visible_count=len(items),
        summary=dso_clinic_summary_Out(
            total_clinics=len(matching),  # the search's matches, whatever the status filter
            active_clinics=sum(1 for clinic in shown if clinic_status(clinic) == "active"),
            disabled_clinics=sum(1 for clinic in shown if clinic_status(clinic) == "disabled"),
            needs_attention=sum(1 for reason in attention.values() if reason is not None),
            synced_today=sum(synced_today.values()),
        ),
        items=items,
    )
    logger.info("Built DSO clinic page", extra={
        **log_ctx, "matched_clinics": len(matching), "returned_items": len(items),
        "active_clinics": response.summary.active_clinics, "disabled_clinics": response.summary.disabled_clinics,
        "needs_attention": response.summary.needs_attention, "synced_today": response.summary.synced_today})
    return response


def _clinics_matching(dso_id: UUID, search: str | None):
    query = select(RegisteredClinics).where(RegisteredClinics.dso_id == dso_id)
    if search:
        pattern = f"%{search.strip()}%"
        query = query.where(or_(
            RegisteredClinics.clinic_name.ilike(pattern),
            RegisteredClinics.clinic_timezone.ilike(pattern),
            cast(RegisteredClinics.clinic_number, String).ilike(pattern),
        ))
    # The id settles ties, so clinics with the same name keep their place from page to page.
    return query.order_by(RegisteredClinics.clinic_name.asc(), RegisteredClinics.id.asc())


async def _synced_today(db: AsyncSession, clinics) -> dict[UUID, int]:
    """Logs synced today, per clinic. "Today" is each clinic's own day, in its own timezone.
    Only today's logs are read, through the (clinic_id, sync_status, started_at) index."""
    if not clinics:
        return {}
    rows = (await db.execute(
        select(AppointmentSyncLog.clinic_id, func.count())
        .where(AppointmentSyncLog.sync_status == SyncStatus.PROCESSED,
               on_local_days(AppointmentSyncLog.clinic_id, AppointmentSyncLog.started_at,
                             [(clinic.id, clinic.clinic_timezone) for clinic in clinics], None, None))
        .group_by(AppointmentSyncLog.clinic_id))).all()
    return {UUID(str(clinic_id)): count for clinic_id, count in rows}


async def _last_sync_at(db: AsyncSession, clinic_ids: list[UUID]) -> dict[UUID, datetime]:
    """Each clinic's latest sync log. A subquery per clinic, so each is one lookup in the
    (clinic_id, started_at) index however long the clinic's history is."""
    if not clinic_ids:
        return {}
    latest = (select(func.max(AppointmentSyncLog.started_at))
              .where(AppointmentSyncLog.clinic_id == RegisteredClinics.id).scalar_subquery())
    rows = (await db.execute(select(RegisteredClinics.id, latest).where(RegisteredClinics.id.in_(clinic_ids)))).all()
    return {UUID(str(clinic_id)): at for clinic_id, at in rows if at is not None}


async def _clinic_roles(db: AsyncSession, user_id: UUID, clinic_ids: list[UUID]) -> dict[UUID, RoleAssignment]:
    if not clinic_ids:
        return {}
    roles = (await db.scalars(select(RoleAssignment).where(
        RoleAssignment.user_id == user_id,
        RoleAssignment.scope_type == ScopeType.CLINIC,
        RoleAssignment.clinic_id.in_(clinic_ids),
        RoleAssignment.is_active.is_(True),
    ))).all()
    return {UUID(str(role.clinic_id)): role for role in roles if role.clinic_id is not None}

    

######## disable CLINIC 
async def disable_dso_clinic(
    db: AsyncSession,
    *,
    dso_id: UUID,
    clinic_id: UUID,
    disabled_by:UUID
)-> dso_clinic_disabled_out:

    clinic = await db.scalar(select(RegisteredClinics).where(RegisteredClinics.id == clinic_id, RegisteredClinics.dso_id == dso_id).limit(1))

    if clinic is None:
        logger.warning(
            "Clinic not found while disabling DSO clinic",
            extra={
                "dso_id": str(dso_id),
                "clinic_id": str(clinic_id),
                "disabled_by": str(disabled_by),
            },
        )
        raise NotFound("Clinic not found in this DSO")
    now = datetime.now(timezone.utc)

    if not clinic.is_disabled:
        clinic.is_disabled = True
        clinic.disabled_at = now 
        clinic.disabled_by = disabled_by

        try:
            # In both logs: the DSO's log shows who switched its clinics off.
            record_event(db, by=await person_by_id(db, disabled_by), action="clinic_disabled", category="organization",
                         summary=f"Switched off the clinic {clinic.clinic_name}", target=clinic.clinic_name,
                         clinic_id=clinic.id, dso_id=dso_id, entity_type="clinic", entity_id=clinic.id)
            await db.commit()
            await db.refresh(clinic)
            await invalidate_dso_clinic_list_cache(dso_id=dso_id)
            logger.info(
                "Clinic disabled successfully",
                extra={
                    "dso_id": str(dso_id),
                    "clinic_id": str(clinic.id),
                    "clinic_name": clinic.clinic_name,
                    "disabled_by": str(disabled_by),
                },
            )
        except SQLAlchemyError:
            await db.rollback()
            logger.exception(
                "Failed to disable clinic",
                extra={
                    "dso_id": str(dso_id),
                    "clinic_id": str(clinic_id),
                    "disabled_by": str(disabled_by),
                },
            )
            raise OperationFailed("Unable to disable clinic at this time")
        

    else:
        logger.info(
            "Disable requested for already-disabled clinic",
            extra={
                "dso_id": str(dso_id),
                "clinic_id": str(clinic.id),
                "clinic_name": clinic.clinic_name,
                "disabled_by": str(disabled_by),
            },
        )

    await invalidate_dso_clinic_list_cache(dso_id=dso_id)

    logger.info(
        "Invalidated DSO clinic list cache after disable",
        extra={
            "dso_id": str(dso_id),
            "clinic_id": str(clinic.id),
        },
    )

    return dso_clinic_disabled_out(
        id=clinic.id,
        clinic_name=clinic.clinic_name,
        status="disabled",
        disabled_at=clinic.disabled_at or now,
    )
