"""Reading a DSO's or a clinic's audit log, newest first, a page at a time.

A page ends with a cursor: the time and id of its last row. The next page is the rows older
than that, so a row written meanwhile never shifts a page or appears twice. Only rows written
for these logs are read (shown): rows for our team, and rows from before the logs existed,
are not. Who did it is returned by name and email; the person's id stays here.
"""
import base64
import json
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.cache.audit_log_cache import audit_log_scope, page_cache_key, page_ttl_seconds
from app.infrastructure.cache.versioned import cached
from app.models.entities import Audit_logs
from app.schemas.api import audit_log_page_out, audit_log_row_out
from app.services.clinic_health import as_utc
from app.services.errors import InvalidRequest


async def audit_log_page(db: AsyncSession, *, kind: str, scope_id: UUID, category: str | None,
                         cursor: str | None, limit: int) -> audit_log_page_out:
    """kind "dso": the DSO's log; "clinic": the clinic's. Cached (audit_log_cache)."""
    key = page_cache_key(kind=kind, scope_id=scope_id, category=category, cursor=cursor, limit=limit)

    async def build() -> dict:
        page = await _build_page(db, kind=kind, scope_id=scope_id, category=category, cursor=cursor, limit=limit)
        return page.model_dump(mode="json")

    return audit_log_page_out(**await cached(audit_log_scope(kind, scope_id), key, page_ttl_seconds(cursor), build))


async def _build_page(db: AsyncSession, *, kind: str, scope_id: UUID, category: str | None, cursor: str | None,
                      limit: int) -> audit_log_page_out:
    scope = Audit_logs.dso_id if kind == "dso" else Audit_logs.clinic_id
    query = select(Audit_logs).where(Audit_logs.shown.is_(True), scope == scope_id)
    if category is not None:
        query = query.where(Audit_logs.category == category)
    if cursor:
        at, row_id = _decode_cursor(cursor)
        query = query.where(or_(Audit_logs.created_at < at,
                                and_(Audit_logs.created_at == at, Audit_logs.id < row_id)))
    rows = list((await db.scalars(query.order_by(Audit_logs.created_at.desc(), Audit_logs.id.desc())
                                  .limit(limit + 1))).all())
    more = len(rows) > limit
    rows = rows[:limit]
    return audit_log_page_out(items=[_row_out(row) for row in rows],
                              next_cursor=_encode_cursor(rows[-1]) if more else None)


def _row_out(row: Audit_logs) -> audit_log_row_out:
    return audit_log_row_out(id=row.id, at=as_utc(row.created_at), who=row.actor_name, who_email=row.actor_email,
                             who_kind=row.actor_kind, action=row.action, category=row.category, summary=row.summary,
                             target=row.target, result=row.status)


def _encode_cursor(row: Audit_logs) -> str:
    raw = json.dumps({"at": as_utc(row.created_at).isoformat(), "id": str(row.id)}).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        return datetime.fromisoformat(payload["at"]), UUID(payload["id"])
    except Exception as exc:
        raise InvalidRequest("Invalid cursor") from exc
