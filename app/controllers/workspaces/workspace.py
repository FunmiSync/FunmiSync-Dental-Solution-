from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import (
    accept_agreements_request, change_full_name_request, message_out, my_password_change_request, my_password_code_out,
    my_profile_out, my_workspaces_out,
)
from app.security.oauth2 import get_current_user
from app.services import agreements
from app.services.auth import password_reset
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


@router.post("/password/code", status_code=status.HTTP_202_ACCEPTED, response_model=my_password_code_out)
async def send_my_password_code(current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Settings > Security: a 6-digit code to your own account's email, never another address
    (owner, 2026-12-16). sent_to is that email, masked. 429: wait before asking again."""
    return await password_reset.send_my_code(db, user_id=current_user.id)


@router.post("/password", response_model=message_out)
async def change_my_password(payload: my_password_change_request, current_user: Users = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)):
    """Settings > Security: your new password, with the code your email got. Signs you out on every
    device, this one too."""
    return await password_reset.change_my_password(db, user_id=current_user.id, code=payload.code,
                                                   new_password=payload.new_password)


@router.post("/agreements", status_code=status.HTTP_204_NO_CONTENT)
async def accept_agreements(payload: accept_agreements_request, request: Request,
                            current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The one-time agreements screen (owner, 2026-12-15): your own Terms of Service and Privacy
    Policy, and the Business Associate Agreement of a business you are an admin of. 409: the
    version read is no longer current; 403: not an admin of that business."""
    await agreements.accept(db, user=current_user, payload=payload, seen=agreements.seen_from(request))
