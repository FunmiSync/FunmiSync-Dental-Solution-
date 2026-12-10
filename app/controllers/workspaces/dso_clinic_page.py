from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from app.security.oauth2 import get_current_user
from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import dso_clinic_disabled_out, dso_clinic_enabled_out, dso_clinic_list_out
from app.services.dso_clinic_page_service import build_dso_clinic_list, disable_dso_clinic, enable_dso_clinic
from app.security.rbac import require_dso_access, require_dso_manage


router = APIRouter(prefix="/dsos", tags=["DSO Clinics"])


@router.get("/{dso_id}/clinics", response_model=dso_clinic_list_out)
async def get_dso_clinics(
    dso_id: UUID,
    search: str | None = Query(default=None, max_length=100),
    status_filter: Literal["active", "disabled"] | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_access(db=db, user_id=current_user.id, dso_id=dso_id)

    return await build_dso_clinic_list(
        db,
        dso_id=dso_id,
        user_id=current_user.id,
        search=search,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
    )


@router.patch(
    "/{dso_id}/clinics/{clinic_id}/disable",
    response_model=dso_clinic_disabled_out,
    status_code=status.HTTP_200_OK,
)
async def disable_clinic_from_dso(
    dso_id: UUID,
    clinic_id: UUID,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_manage(db=db, user_id=current_user.id, dso_id=dso_id)

    return await disable_dso_clinic(
        db,
        dso_id=dso_id,
        clinic_id=clinic_id,
        disabled_by=current_user.id,
    )


@router.patch(
    "/{dso_id}/clinics/{clinic_id}/enable",
    response_model=dso_clinic_enabled_out,
    status_code=status.HTTP_200_OK,
)
async def enable_clinic_from_dso(
    dso_id: UUID,
    clinic_id: UUID,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Switch the clinic back on: the DSO's admins and managers, as for switching it off."""
    await require_dso_manage(db=db, user_id=current_user.id, dso_id=dso_id)
    return await enable_dso_clinic(db, dso_id=dso_id, clinic_id=clinic_id, enabled_by=current_user.id)
