from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.security.oauth2 import get_current_user
from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import change_team_member_role_request, team_member_list_out, team_member_row_out
from app.security.rbac import require_clinic_access, require_clinic_manage, require_dso_access, require_dso_manage
from app.services import team_member_service
from app.services.team_member_service import build_clinic_team_members_cached, build_dso_team_members_cached

router = APIRouter(tags=["Team"])


@router.get("/dsos/{dso_id}/team", response_model=team_member_list_out)
async def get_dso_team_members(
    dso_id: UUID,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_access(db=db, user_id=current_user.id, dso_id=dso_id)
    return await build_dso_team_members_cached(db, dso_id=dso_id)




@router.get("/clinics/{clinic_id}/team", response_model=team_member_list_out)
async def get_clinic_team_members(
    clinic_id: UUID,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_clinic_access(db=db, user_id=current_user.id, clinic_id=clinic_id)
    return await build_clinic_team_members_cached(db, clinic_id=clinic_id)


# Changing the team (owner, 2026-12-09). The admin changes roles; the admin and managers remove
# members, a manager staff only; nobody changes the admin or themselves (services.team_member_service).

@router.patch("/dsos/{dso_id}/team/{user_id}", response_model=team_member_row_out)
async def change_dso_team_member_role(
    dso_id: UUID,
    user_id: UUID,
    payload: change_team_member_role_request,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_manage(db=db, user_id=current_user.id, dso_id=dso_id)
    return await team_member_service.change_member_role(
        db, team_member_service.dso_team(dso_id), by=current_user, user_id=user_id, role=payload.role)


@router.delete("/dsos/{dso_id}/team/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_dso_team_member(
    dso_id: UUID,
    user_id: UUID,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_manage(db=db, user_id=current_user.id, dso_id=dso_id)
    await team_member_service.remove_member(db, team_member_service.dso_team(dso_id), by=current_user, user_id=user_id)


@router.patch("/clinics/{clinic_id}/team/{user_id}", response_model=team_member_row_out)
async def change_clinic_team_member_role(
    clinic_id: UUID,
    user_id: UUID,
    payload: change_team_member_role_request,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_clinic_manage(db=db, user_id=current_user.id, clinic_id=clinic_id)
    return await team_member_service.change_member_role(
        db, team_member_service.clinic_team(clinic_id), by=current_user, user_id=user_id, role=payload.role)


@router.delete("/clinics/{clinic_id}/team/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_clinic_team_member(
    clinic_id: UUID,
    user_id: UUID,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_clinic_manage(db=db, user_id=current_user.id, clinic_id=clinic_id)
    await team_member_service.remove_member(
        db, team_member_service.clinic_team(clinic_id), by=current_user, user_id=user_id)
