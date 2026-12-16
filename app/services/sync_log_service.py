import base64
import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal, TypeAlias, cast
from uuid import UUID
from app.services.errors import InvalidRequest, NotFound
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from app.security.encryption import decode_secret, decode_json_secret
from app.models.entities import AppointmentSyncLog, InboundEvent, RegisteredClinics, SyncStatus
from app.schemas.api import sync_log_clinic_option_out, sync_log_page_out, sync_log_row_out, sync_log_summary_out, sync_log_detail_out
from app.infrastructure.cache.sync_log_cache import page_cache_key, page_ttl_seconds, summary_cache_key, summary_ttl_seconds, sync_log_scope
from app.infrastructure.cache.versioned import cached
import logging
from app.security.search_index import name_search_token
from app.services.clinic_time import on_local_days
from app.integrations.crm.registry import crm_name
from app.integrations.practice.registry import practice_system_name

logger = logging.getLogger(__name__)



SyncDirectionValue: TypeAlias = Literal["crm_to_od", "od_to_crm"]
SyncStatusValue: TypeAlias = Literal[
    "queued",
    "processing",
    "retrying",
    "pending",
    "processed",
    "failed",
]
# A write a dental system makes later (practice_writes): accepted, not yet written there.
WRITE_PENDING = "pending"
SyncLogQueryRow: TypeAlias = tuple[AppointmentSyncLog, RegisteredClinics]


def _direction_value(value: object) -> SyncDirectionValue:
    raw_value = getattr(value, "value", value)
    normalized = str(raw_value).lower()

    if normalized == "crm_to_od":
        return "crm_to_od"
    if normalized == "od_to_crm":
        return "od_to_crm"

    raise ValueError(f"Unsupported sync direction: {value}")


def _status_value(value: object) -> SyncStatusValue:
    raw_value = getattr(value, "value", value)
    normalized = str(raw_value).lower()

    if normalized == "queued":
        return "queued"
    if normalized == "processing":
        return "processing"
    if normalized == "retrying":
        return "retrying"
    if normalized == "processed":
        return "processed"
    if normalized == "failed":
        return "failed"

    raise ValueError(f"Unsupported sync status: {value}")


def _with_status(query, status: SyncStatus):
    """Synced (processed) leaves out what a dental system has not written yet: it reads Pending."""
    query = query.filter(AppointmentSyncLog.sync_status == status)
    if status == SyncStatus.PROCESSED:
        query = query.filter(or_(AppointmentSyncLog.write_state.is_(None),
                                 AppointmentSyncLog.write_state != WRITE_PENDING))
    return query


def direction_label(direction: SyncDirectionValue, clinic: RegisteredClinics) -> str:
    """Which way the change went, in the clinic's own systems, e.g. "GoHighLevel -> OpenDental"."""
    crm, system = crm_name(clinic.crm_type), practice_system_name(clinic)
    return {"crm_to_od": f"{crm} -> {system}", "od_to_crm": f"{system} -> {crm}"}[direction]


def status_label(status: SyncStatusValue) -> str:
    mapping = {
        "queued": "In Progress",
        "processing": "In Progress",
        "retrying": "Needs Retry",
        "pending": "Pending",
        "processed": "Synced",
        "failed": "Failed",
    }
    return mapping[status]


def record_label(log: AppointmentSyncLog) -> str:
    if log.apt_num is not None:
        return f"Appointment - Apt_{log.apt_num}"
    if log.event_id:
        return f"Appointment - {log.event_id}"
    return "Appointment"


def what_happened(log: AppointmentSyncLog) -> str:
    operation = (log.operation or "").strip().lower()
    appointment_status = (log.appointment_status or "").strip().lower()

    if appointment_status in {"cancelled", "canceled"}:
        return "Appointment Cancelled"
    if operation in {"create", "created"}:
        return "Appointment Created"
    if operation in {"update", "updated"}:
        return "Appointment Updated"
    if operation == "unchanged":
        return "Appointment Unchanged"
    if operation == "superseded":
        return "Skipped: A Newer Change Was Already Sent"

    return "Appointment Sync"


def _encode_cursor(started_at: datetime, row_id: UUID) -> str:
    payload = {
        "started_at": started_at.isoformat(),
        "id": str(row_id),
    }
    raw = json.dumps(payload).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("utf-8")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("utf-8"))
        payload = json.loads(raw.decode("utf-8"))
        started_at = datetime.fromisoformat(payload["started_at"])
        row_id = UUID(payload["id"])
        return started_at, row_id
    except Exception as exc:
        raise InvalidRequest("Invalid cursor") from exc


async def _on_local_days(db: AsyncSession, date_from: date | None, date_to: date | None, *,
                         dso_id: UUID | None = None, clinic_id: UUID | None = None):
    """Logs started on those days of their own clinic's calendar (each clinic's "today" if
    no dates are given). A DSO's clinics can be in different timezones: each counts by its own."""
    if date_from is not None and date_to is not None and date_from > date_to:
        raise InvalidRequest("date_from cannot be after date_to")
    query = select(RegisteredClinics.id, RegisteredClinics.clinic_timezone)
    query = query.where(RegisteredClinics.id == clinic_id) if clinic_id is not None else \
        query.where(RegisteredClinics.dso_id == dso_id)
    clinics = [(row[0], row[1]) for row in (await db.execute(query)).all()]
    return on_local_days(AppointmentSyncLog.clinic_id, AppointmentSyncLog.started_at, clinics, date_from, date_to)


def apply_sync_log_search(query, search: str | None ):
    if not search:
        return query
    
    term = " ".join(search.lower().strip().split())
    if not term:
        return query

    pattern = f"%{term}%"

    return query.filter(
        or_(
            AppointmentSyncLog.patient_name_search.contains(name_search_token(term) or "__no_name_match__", autoescape=True),
            AppointmentSyncLog.event_id.ilike(pattern),
            AppointmentSyncLog.reason.ilike(pattern),
        )
    )


def base_scope_query(dso_id: UUID):
    return (
        select(AppointmentSyncLog, RegisteredClinics)
        .join(RegisteredClinics, AppointmentSyncLog.clinic_id == RegisteredClinics.id)
        .options(load_only(RegisteredClinics.id, RegisteredClinics.clinic_name, RegisteredClinics.clinic_timezone,
                           RegisteredClinics.crm_type))
        .filter(RegisteredClinics.dso_id == dso_id)
    )

def clinic_scope_query(clinic_id: UUID):
    return (
        select(AppointmentSyncLog, RegisteredClinics)
        .join(RegisteredClinics, AppointmentSyncLog.clinic_id == RegisteredClinics.id)
        .options(load_only(RegisteredClinics.id, RegisteredClinics.clinic_name, RegisteredClinics.clinic_timezone,
                           RegisteredClinics.crm_type))
        .filter(RegisteredClinics.id == clinic_id)
    )


def serialize_key(log: AppointmentSyncLog, clinic: RegisteredClinics) -> sync_log_row_out:
    raw_direction = _direction_value(log.direction)
    raw_status = _status_value(log.sync_status)
    if raw_status == "processed" and log.write_state == WRITE_PENDING:
        raw_status = "pending"  # the dental system accepted it; its server has not written it yet

    return sync_log_row_out(
        id=log.id,
        started_at=log.started_at,
        clinic_id=clinic.id,
        clinic_name=clinic.clinic_name,
        clinic_timezone=clinic.clinic_timezone,
        patient_name=decode_secret(log.patient_name),
        record_label=record_label(log),
        what_happened=what_happened(log),
        direction=raw_direction,
        direction_label=direction_label(raw_direction, clinic),
        status=raw_status,
        status_label=status_label(raw_status),
        reason=log.reason,
        event_id=log.event_id,
        apt_num=log.apt_num,
        operation=log.operation,
        attempt_count=log.attempt_count,
    )

#DSO LEVEL 
async def build_dso_summary(
    db: AsyncSession,
    dso_id: UUID,
    clinic_id: UUID | None,
    date_from: date | None,
    date_to: date | None,
) -> sync_log_summary_out:
    conditions = [RegisteredClinics.dso_id == dso_id, await _on_local_days(db, date_from, date_to, dso_id=dso_id)]
    if clinic_id is not None:
        conditions.append(AppointmentSyncLog.clinic_id == clinic_id)
    return await _status_totals(db, *conditions)


async def _status_totals(db: AsyncSession, *conditions) -> sync_log_summary_out:
    """The summary's four totals over the logs matching conditions, in one query: one
    count(*) FILTER (WHERE status ...) each, instead of a query per total."""
    status = AppointmentSyncLog.sync_status
    pending = AppointmentSyncLog.write_state == WRITE_PENDING
    synced, in_progress, retrying, failed = (await db.execute(
        select(func.count().filter(status == SyncStatus.PROCESSED, or_(AppointmentSyncLog.write_state.is_(None),
                                                                      ~pending)),
               func.count().filter(or_(status.in_([SyncStatus.QUEUED, SyncStatus.PROCESSING]),
                                       and_(status == SyncStatus.PROCESSED, pending))),
               func.count().filter(status == SyncStatus.RETRYING),
               func.count().filter(status == SyncStatus.FAILED))
        .select_from(AppointmentSyncLog)
        .join(RegisteredClinics, AppointmentSyncLog.clinic_id == RegisteredClinics.id)
        .where(*conditions))).one()
    return sync_log_summary_out(synced_today=synced, in_progress=in_progress, needs_attention=retrying, failed=failed)

#DSO Summary cache
async def build_summary_cached(
        db: AsyncSession,
        *,
        dso_id: UUID,
        clinic_id:UUID | None,
        date_from: date | None,
        date_to: date | None
)-> sync_log_summary_out:
    key = summary_cache_key(scope="dso", scope_id=dso_id, clinic_filter_id=clinic_id,
                            date_from=date_from, date_to=date_to)

    async def build() -> dict:
        summary = await build_dso_summary(db, dso_id=dso_id, clinic_id=clinic_id, date_from=date_from, date_to=date_to)
        return summary.model_dump(mode="json")

    return sync_log_summary_out(**await cached(sync_log_scope("dso", dso_id), key,
                                               summary_ttl_seconds(date_from=date_from, date_to=date_to), build))



# CLINIC LEVEL 
async def build_clinic_level_summary(db: AsyncSession, clinic_id: UUID, date_from: date | None, date_to: date | None) -> sync_log_summary_out:

    return await _status_totals(db, RegisteredClinics.id == clinic_id,
                                await _on_local_days(db, date_from, date_to, clinic_id=clinic_id))


#clinic summary cache 
async def build_clinic_level_summary_cached(
        db: AsyncSession,
        *,
        clinic_id: UUID,
        date_from: date | None,
        date_to: date | None
) -> sync_log_summary_out:
    
    key = summary_cache_key(scope="clinic", scope_id=clinic_id, clinic_filter_id=None,
                            date_from=date_from, date_to=date_to)

    async def build() -> dict:
        summary = await build_clinic_level_summary(db, clinic_id=clinic_id, date_from=date_from, date_to=date_to)
        return summary.model_dump(mode="json")

    return sync_log_summary_out(**await cached(sync_log_scope("clinic", clinic_id), key,
                                               summary_ttl_seconds(date_from=date_from, date_to=date_to), build))


#DSO LEVEL 
async def build_clinic_options(
    db: AsyncSession,
    dso_id: UUID,
) -> list[sync_log_clinic_option_out]:
    clinics = cast(
        list[RegisteredClinics],
        (await db.scalars(
            select(RegisteredClinics)
            .options(load_only(RegisteredClinics.id, RegisteredClinics.clinic_name))
            .filter_by(dso_id=dso_id)
            .order_by(RegisteredClinics.clinic_name.asc())
        )).all(),
    )

    return [
        sync_log_clinic_option_out(id=clinic.id, name=clinic.clinic_name)
        for clinic in clinics
    ]


#clininc level 
async def build_single_clinic_option(db: AsyncSession, clinic_id: UUID) -> list[sync_log_clinic_option_out]:
    clinic = cast(
        RegisteredClinics | None,
        await db.scalar(
            select(RegisteredClinics)
            .options(load_only(RegisteredClinics.id, RegisteredClinics.clinic_name))
            .filter_by(id=clinic_id)
            .limit(1)
        ),
    )

    if clinic is None :
        raise NotFound("Clinic not Found")

    return [
        sync_log_clinic_option_out(
            id = clinic.id,
            name= clinic.clinic_name
        )
    ]


###DSO LEVEL
async def build_items(
    db: AsyncSession,
    *,
    dso_id: UUID,
    clinic_id: UUID | None,
    status: SyncStatus | None,
    search: str | None ,
    limit: int,
    date_from: date | None,
    date_to: date | None,
    cursor: str | None,
) -> tuple[list[sync_log_row_out], str | None]:
    query = base_scope_query(dso_id).filter(await _on_local_days(db, date_from, date_to, dso_id=dso_id))

    if clinic_id is not None:
        query = query.filter(AppointmentSyncLog.clinic_id == clinic_id)

    if status is not None:
        query = _with_status(query, status)

    query = apply_sync_log_search(query, search)

    if cursor:
        cursor_started_at, cursor_id = _decode_cursor(cursor)
        query = query.filter(
            or_(
                AppointmentSyncLog.started_at < cursor_started_at,
                and_(
                    AppointmentSyncLog.started_at == cursor_started_at,
                    AppointmentSyncLog.id < cursor_id,
                ),
            )
        )

    rows = cast(
        list[SyncLogQueryRow],
        (await db.execute(query.order_by(
            AppointmentSyncLog.started_at.desc(),
            AppointmentSyncLog.id.desc(),
        ).limit(limit + 1))).all(),
    )

    has_more = len(rows) > limit
    if has_more:
        rows = rows[:limit]

    items = [serialize_key(log, clinic) for log, clinic in rows]

    next_cursor: str | None = None
    if has_more and rows:
        last_log, _last_clinic = rows[-1]
        next_cursor = _encode_cursor(last_log.started_at, last_log.id)

    return items, next_cursor


# dso items cached
async def build_dso_items_cached(
        db: AsyncSession,
        *,
        dso_id: UUID,
        clinic_id: UUID | None,
        status: SyncStatus | None,
        search: str | None,
        limit: int,
        date_from: date | None,
        date_to: date | None,
        cursor: str | None
) -> tuple[list[sync_log_row_out], str | None]:
    key = page_cache_key(scope="dso", scope_id=dso_id, clinic_filter_id=clinic_id,
                         status=status.value if status else None, search=search, date_from=date_from,
                         date_to=date_to, cursor=cursor, limit=limit)

    async def build() -> dict:
        return _page_payload(*await build_items(db, dso_id=dso_id, clinic_id=clinic_id, status=status, search=search,
                                                limit=limit, date_from=date_from, date_to=date_to, cursor=cursor))

    return _page_from_payload(await cached(sync_log_scope("dso", dso_id), key,
                                           page_ttl_seconds(date_from=date_from, date_to=date_to, cursor=cursor), build))


def _page_payload(items: list[sync_log_row_out], next_cursor: str | None) -> dict:
    return {"items": [item.model_dump(mode="json") for item in items], "next_cursor": next_cursor}


def _page_from_payload(payload: dict) -> tuple[list[sync_log_row_out], str | None]:
    return [sync_log_row_out(**item) for item in payload["items"]], payload["next_cursor"]



##CLINIC LEVEL 
async def build_clinic_items(
        db: AsyncSession,
        *,
        clinic_id: UUID,
        status: SyncStatus | None,
        search: str | None,
        limit: int,
        date_from: date | None,
        date_to: date | None,
        cursor: str | None
) -> tuple[list[sync_log_row_out], str | None]:

    
    query = clinic_scope_query(clinic_id).filter(await _on_local_days(db, date_from, date_to, clinic_id=clinic_id))

    if status is not None:
        query = _with_status(query, status)

    query = apply_sync_log_search(query, search)
    
    if cursor:
        cursor_started_at, cursor_id = _decode_cursor(cursor)
        query = query.filter(or_(
            AppointmentSyncLog.started_at < cursor_started_at,
            and_(AppointmentSyncLog.started_at == cursor_started_at, AppointmentSyncLog.id < cursor_id),
        ))


    rows = cast(list[SyncLogQueryRow], (await db.execute(query.order_by(AppointmentSyncLog.started_at.desc(), AppointmentSyncLog.id.desc()).limit(limit + 1))).all())


    has_more =len(rows) > limit

    if has_more:
        rows = rows[:limit]

    items = [serialize_key(log, clinic) for log, clinic in rows]

    next_cursor: str | None = None
    if has_more and rows:
        last_log, _last_clinic = rows[-1]
        next_cursor = _encode_cursor(last_log.started_at, last_log.id)
    
    return items, next_cursor 



async def build_clinic_items_cached(
        db: AsyncSession,
        *,
        clinic_id:UUID,
        status: SyncStatus | None,
        search: str | None,
        limit: int,
        date_from: date | None,
        date_to: date | None,
        cursor: str | None
        )-> tuple[list[sync_log_row_out], str | None]:
        
    key = page_cache_key(scope="clinic", scope_id=clinic_id, clinic_filter_id=None,
                         status=status.value if status else None, search=search, date_from=date_from,
                         date_to=date_to, cursor=cursor, limit=limit)

    async def build() -> dict:
        return _page_payload(*await build_clinic_items(db, clinic_id=clinic_id, status=status, search=search,
                                                       limit=limit, date_from=date_from, date_to=date_to,
                                                       cursor=cursor))

    return _page_from_payload(await cached(sync_log_scope("clinic", clinic_id), key,
                                           page_ttl_seconds(date_from=date_from, date_to=date_to, cursor=cursor), build))
        

    
###DSO LEVEL
async def build_page_snapshot(
    db: AsyncSession,
    *,
    dso_id: UUID,
    clinic_id: UUID | None,
    status: SyncStatus | None,
    search: str | None,
    limit: int,
    date_from: date | None,
    date_to: date | None,
    cursor: str | None,
) -> sync_log_page_out:
    items, next_cursor = await build_items(
        db,
        dso_id=dso_id,
        clinic_id=clinic_id,
        status=status,
        search=search,
        limit=limit,
        date_from=date_from,
        date_to=date_to,
        cursor=cursor,
    )

    return sync_log_page_out(
        generated_at=datetime.now(timezone.utc),
        visible_count=len(items),
        summary=await build_dso_summary(
            db,
            dso_id=dso_id,
            clinic_id=clinic_id,
            date_from=date_from,
            date_to=date_to,
        ),
        clinics=await build_clinic_options(db, dso_id),
        items=items,
        next_cursor=next_cursor,
    )



async def build_dso_page_snapshot_cached(
        db: AsyncSession,
        *,
        dso_id:UUID,
        clinic_id: UUID| None,
        status: SyncStatus | None,
        search: str | None,
        limit:int,
        date_from: date | None,
        date_to: date | None,
        cursor: str | None
) -> sync_log_page_out:
    
    items, next_cursor = await build_dso_items_cached(
        db,
        dso_id=dso_id,
        clinic_id=clinic_id,
        status=status,
        search=search,
        limit=limit,
        date_from=date_from,
        date_to=date_to,
        cursor=cursor
    )

    return sync_log_page_out(
        generated_at=datetime.now(timezone.utc),
        visible_count=len(items),
        summary=await build_summary_cached(
            db,
            dso_id=dso_id,
            clinic_id= clinic_id,
            date_from=date_from,
            date_to=date_to,
        ),
        clinics= await build_clinic_options(db, dso_id),
        items= items,
        next_cursor= next_cursor
    )


    #####CLINIC LEVEL 
async def build_clinic_page_snapshot(
        db: AsyncSession,
        *,
        clinic_id: UUID,
        status: SyncStatus | None,
        search: str | None,
        limit: int,
        date_from: date | None,
        date_to: date | None,
        cursor: str | None

) -> sync_log_page_out:
    
    items, next_cursor = await build_clinic_items(
        db, clinic_id = clinic_id, status=status, search= search, limit=limit, date_from = date_from, date_to = date_to, cursor=cursor 
    )
    
    return sync_log_page_out(
        generated_at = datetime.now(timezone.utc),
        visible_count= len(items),
        summary= await build_clinic_level_summary(
            db, clinic_id = clinic_id, date_from = date_from, date_to= date_to
        ),
        clinics = await build_single_clinic_option(db, clinic_id),
        items= items,
        next_cursor=next_cursor

    )



async def build_clinic_page_snapshot_cached(
    db: AsyncSession,
    *,
    clinic_id: UUID,
    status: SyncStatus | None,
    search: str | None,
    limit: int,
    date_from: date | None,
    date_to: date | None,
    cursor: str | None,
) -> sync_log_page_out:
    items, next_cursor = await build_clinic_items_cached(
        db,
        clinic_id=clinic_id,
        status=status,
        search=search,
        limit=limit,
        date_from=date_from,
        date_to=date_to,
        cursor=cursor,
    )

    return sync_log_page_out(
        generated_at=datetime.now(timezone.utc),
        visible_count=len(items),
        summary=await build_clinic_level_summary_cached(
            db,
            clinic_id=clinic_id,
            date_from=date_from,
            date_to=date_to,
        ),
        clinics=await build_single_clinic_option(db, clinic_id),
        items=items,
        next_cursor=next_cursor,
    )

####dso level 
async def build_sync_log_detail(
        db: AsyncSession,
        *,
        dso_id: UUID,
        sync_log_id: UUID
) -> sync_log_detail_out:
    
    row = cast(SyncLogQueryRow | None, (await db.execute(base_scope_query(dso_id).filter(AppointmentSyncLog.id == sync_log_id).limit(1))).first())

    if row is None:
        raise NotFound("Sync log not found")
    
    log, clinic = row 
    base = serialize_key(log, clinic)

    return sync_log_detail_out(
        **base.model_dump(),
        completed_at = log.completed_at,
        appointment_id = log.appointment_id,
        inbound_event_id= log.inbound_event_id,
        pat_id = log.pat_id,
        appointment_status = log.appointment_status,
        payload = await _detail_payload(db, log)
    )


async def _detail_payload(db: AsyncSession, log: AppointmentSyncLog) -> dict | None:
    """The webhook payload behind a sync log, from its one stored copy.

    Logs created since the payload is stored once keep none themselves: the inbound event
    holds it. Older logs still have their own copy, which is used first."""
    if log.payload:
        return decode_json_secret(log.payload)
    if log.inbound_event_id is None:
        return None
    stored = await db.scalar(select(InboundEvent.payload).where(InboundEvent.id == log.inbound_event_id).limit(1))
    return decode_json_secret(stored) if stored else None


async def build_clinic_sync_log_detail(
    db: AsyncSession,
    *,
    clinic_id: UUID,
    sync_log_id: UUID,
) -> sync_log_detail_out:
    row = cast(
        SyncLogQueryRow | None,
        (await db.execute(
            clinic_scope_query(clinic_id)
            .filter(AppointmentSyncLog.id == sync_log_id)
            .limit(1)
        )).first(),
    )

    if row is None:
        raise NotFound("Sync log not found")

    log, clinic = row
    base = serialize_key(log, clinic)

    return sync_log_detail_out(
        **base.model_dump(),
        completed_at=log.completed_at,
        appointment_id=log.appointment_id,
        inbound_event_id=log.inbound_event_id,
        pat_id=log.pat_id,
        appointment_status=log.appointment_status,
        payload=await _detail_payload(db, log),
    )

    
