"""A DSO's dental system, on the DSO's settings (services.dso_dental_settings): do its clinics
share one dental-system database, and the computer that sends its changes. The DSO's whole team
sees it; only its owner changes it (the service checks)."""
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import dso_dental_system_in, dso_dental_system_out, dso_dental_system_saved_out
from app.security.oauth2 import get_current_user
from app.security.rbac import require_dso_access
from app.services.dso_dental_settings import change_dental_system, dental_system_page

router = APIRouter(prefix="/dsos", tags=["DSO Settings"])


@router.get("/{dso_id}/settings/dental-system", response_model=dso_dental_system_out)
async def get_dso_dental_system(
    dso_id: UUID,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_access(db=db, user_id=current_user.id, dso_id=dso_id)
    return await dental_system_page(db, dso_id=dso_id, user_id=current_user.id)


@router.put("/{dso_id}/settings/dental-system", response_model=dso_dental_system_saved_out)
async def change_dso_dental_system(
    dso_id: UUID,
    payload: dso_dental_system_in,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_access(db=db, user_id=current_user.id, dso_id=dso_id)
    return await change_dental_system(db, dso_id=dso_id, payload=payload, by=current_user)
