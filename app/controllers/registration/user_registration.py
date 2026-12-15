import logging

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.schemas.api import (email_request, google_register_request, loginresponse, signup_started_out,
                             signup_verify_request, usercreate)
from app.security.google import verify_google_credentials
from app.services import agreements, signup
from app.services.auth.session import start_login_session
from app.services.registration import create_google_user

logger = logging.getLogger(__name__)

router =  APIRouter(
    prefix = "/register",
    tags =["Registration"]
)


# bcrypt hashing and the Google token check run in a worker thread inside the
# services they call, so these async handlers never block the event loop.
@router.post("", status_code=status.HTTP_202_ACCEPTED, response_model=signup_started_out)
async def registration(payload: usercreate, db: AsyncSession = Depends(get_db)):
    """No account yet: a 6-digit code is emailed, and the account is created when it is entered
    (/register/verify)."""
    return await signup.start(db, full_name=payload.full_name, email=payload.email, password=payload.password)


@router.post("/verify", status_code=status.HTTP_201_CREATED, response_model=loginresponse)
async def verify_registration(payload: signup_verify_request, request: Request, response: Response,
                              db: AsyncSession = Depends(get_db)):
    """The right code creates the account and logs the person in. The Terms of Service and Privacy
    Policy ticked on the sign-up form are saved with it."""
    user = await signup.verify(db, email=payload.email, code=payload.code, password=payload.password,
                               agreements=payload.agreements, seen=agreements.seen_from(request))
    return await start_login_session(user=user, response=response, db=db)


@router.post("/resend-code", status_code=status.HTTP_202_ACCEPTED, response_model=signup_started_out)
async def resend_registration_code(payload: email_request, db: AsyncSession = Depends(get_db)):
    return await signup.resend(db, email=payload.email)


@router.post("/google",status_code= status.HTTP_201_CREATED, response_model= loginresponse)
async def register_with_google(
        payload: google_register_request,
        request: Request,
        response: Response,
        db: AsyncSession =  Depends(get_db)
):
    google_user = await verify_google_credentials(payload.credential)
    user = await create_google_user(db, full_name=payload.full_name, google_user=google_user,
                                    agreements=payload.agreements, seen=agreements.seen_from(request))
    return await start_login_session(user=user, response=response, db=db)
