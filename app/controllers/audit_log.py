"""The audit logs: a DSO's and each clinic's, read by their whole team (staff included).

A DSO's log is for everyone with a role in the DSO; a clinic's for everyone on its team (a
DSO role opens no DSO clinic: see rbac.on_clinic_team). Newest first; pass next_cursor back
as cursor for older rows.
"""
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import AuditCategory, audit_log_page_out
from app.security.oauth2 import get_current_user
from app.security.rbac import require_clinic_access, require_dso_access
from app.services.audit_log_service import audit_log_page

router = APIRouter(tags=["Audit Log"])


@router.get("/dsos/{dso_id}/audit-log", response_model=audit_log_page_out)
async def get_dso_audit_log(
    dso_id: UUID,
    category: AuditCategory | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_access(db, current_user.id, dso_id)
    return await audit_log_page(db, kind="dso", scope_id=dso_id, category=category, cursor=cursor, limit=limit)


@router.get("/clinics/{clinic_id}/audit-log", response_model=audit_log_page_out)
async def get_clinic_audit_log(
    clinic_id: UUID,
    category: AuditCategory | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_clinic_access(db, current_user.id, clinic_id)
    return await audit_log_page(db, kind="clinic", scope_id=clinic_id, category=category, cursor=cursor, limit=limit)
