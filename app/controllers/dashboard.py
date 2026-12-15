"""The Overview: a clinic's own numbers and call list, and a DSO's totals (never a patient)."""
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import clinic_dashboard_out, dso_dashboard_out
from app.security.oauth2 import get_current_user
from app.security.rbac import require_clinic_access, require_dso_access
from app.services.dashboard_service import build_clinic_dashboard_cached, build_dso_dashboard_cached

router = APIRouter(tags=["Dashboard"])

# Never kept by a browser or a proxy: the clinic's page names its patients, and FumiSync's own
# cache (services.dashboard_service) already makes repeat views cheap.
NO_STORE = "private, no-store"


@router.get("/clinics/{clinic_id}/dashboard", response_model=clinic_dashboard_out)
async def get_clinic_dashboard(
    clinic_id: UUID,
    response: Response,
    days: int = Query(default=30),
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # The clinic's own team only: the call list names its patients.
    clinic = await require_clinic_access(db=db, user_id=current_user.id, clinic_id=clinic_id)
    response.headers["Cache-Control"] = NO_STORE
    return await build_clinic_dashboard_cached(db, clinic, days=days)


@router.get("/dsos/{dso_id}/dashboard", response_model=dso_dashboard_out)
async def get_dso_dashboard(
    dso_id: UUID,
    response: Response,
    days: int = Query(default=30),
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_access(db=db, user_id=current_user.id, dso_id=dso_id)
    response.headers["Cache-Control"] = NO_STORE
    return await build_dso_dashboard_cached(db, dso_id, days=days)
