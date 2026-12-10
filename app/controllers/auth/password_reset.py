from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.schemas.api import email_request, message_out, password_reset_request
from app.services.auth import password_reset

router = APIRouter(
    prefix="/password",
    tags=["Auth"]
)


@router.post("/forgot", status_code=status.HTTP_202_ACCEPTED, response_model=message_out)
async def forgot_password(payload: email_request, db: AsyncSession = Depends(get_db)):
    """The same answer whatever the email: whether an account uses it stays private."""
    return await password_reset.forgot(db, email=payload.email)


@router.post("/reset", status_code=status.HTTP_200_OK, response_model=message_out)
async def reset_password(payload: password_reset_request, db: AsyncSession = Depends(get_db)):
    return await password_reset.reset(db, email=payload.email, code=payload.code, new_password=payload.new_password)
