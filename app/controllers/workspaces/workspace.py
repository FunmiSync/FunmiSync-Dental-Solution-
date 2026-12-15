from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import accept_agreements_request, change_full_name_request, my_profile_out, my_workspaces_out
from app.security.oauth2 import get_current_user
from app.services import agreements
from app.services.profile_service import change_full_name
from app.services.workspace_service import build_my_workspaces

router = APIRouter(
    prefix= "/me",
    tags = ["Workspaces"]
    )


@router.get("/workspaces", response_model= my_workspaces_out)
async def get_my_workspaces(current_user : Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await build_my_workspaces(db, user=current_user)


@router.patch("/profile", response_model=my_profile_out)
async def change_my_name(payload: change_full_name_request, current_user: Users = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    """Change your own name (Settings > Profile)."""
    return await change_full_name(db, user_id=current_user.id, full_name=payload.full_name)


@router.post("/agreements", status_code=status.HTTP_204_NO_CONTENT)
async def accept_agreements(payload: accept_agreements_request, request: Request,
                            current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The one-time agreements screen (owner, 2026-12-15): your own Terms of Service and Privacy
    Policy, and the Business Associate Agreement of a business you are an admin of. 409: the
    version read is no longer current; 403: not an admin of that business."""
    await agreements.accept(db, user=current_user, payload=payload, seen=agreements.seen_from(request))
