"""Forgot password: a 6-digit code by email, then a new password.

forgot answers the same whatever the email: whether an account uses it stays private. An
account with a password gets a code (services.email_codes); one that signs in with Google has
no password, and gets a note saying to use "Continue with Google". A deactivated account, or an
email with no account, gets nothing. The limits (one email a minute, five an hour) are kept
quietly: past them, nothing more is sent, and the last code still works.

reset changes the password, signs the person out everywhere, and emails them that it changed.
Every refusal gets the same answer (REJECTED, HTTP 400): wrong, expired or used code, too many
wrong codes, or no code at all (Codex review, 2026-12-09). Different answers would tell whether a
code had been sent, and so whether the email has an account: what forgot keeps private. The real
reason goes to the logs, and the limits still hold (five wrong codes end a code).
"""
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.infrastructure import line_queue
from app.models.entities import Users
from app.security.oauth2 import hashpassword
from app.services import account_emails, email_codes
from app.services.audit_logs import record_audit
from app.services.errors import OperationFailed, ServiceError, TooManyRequests

logger = logging.getLogger(__name__)

SENT = "If an account uses this email, we sent it what it needs to reset the password."
CHANGED = "Password changed. Log in with your new password."
REJECTED = "That code is wrong or has expired. Use the newest code we sent, or ask for a new one."
REPLACE_KEY = "password_reset"


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def forgot(db, *, email: str) -> dict:
    email = email.strip().lower()
    user = await db.scalar(select(Users).where(Users.email == email).limit(1))
    if user is None or not user.is_active:
        return {"message": SENT}
    try:
        if user.auth_provider == "google":
            await email_codes.take_send_slot(db, purpose=email_codes.PASSWORD_RESET, email=email)
            await account_emails.queue(db, to=email, kind="google_sign_in_note", data={"email": email},
                                       replace_key=REPLACE_KEY)
        else:
            code = await email_codes.issue_code(db, purpose=email_codes.PASSWORD_RESET, email=email)
            await account_emails.queue(db, to=email, kind="password_reset_code", data={"email": email, "code": code},
                                       expires_at=_now() + email_codes.CODE_LIFETIME, replace_key=REPLACE_KEY)
        await db.commit()
    except ServiceError:
        await db.rollback()  # past the limits: the same answer, so it tells no one the account exists
        return {"message": SENT}
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Password reset request failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to send a reset code") from exc
    await line_queue.ring_account_emails()
    return {"message": SENT}


async def reset(db, *, email: str, code: str, new_password: str) -> dict:
    """Raises CodeRejected(REJECTED) for every refusal, whatever its reason."""
    email = email.strip().lower()
    try:
        await email_codes.check_code(db, purpose=email_codes.PASSWORD_RESET, email=email, code=code)
    except (email_codes.CodeRejected, TooManyRequests) as exc:
        logger.info("Password reset refused", extra={"reason": str(exc)})
        raise email_codes.CodeRejected(REJECTED) from None
    user = await db.scalar(select(Users).where(Users.email == email).with_for_update().limit(1))
    if user is None or not user.is_active or user.auth_provider == "google":
        # A code is only sent to an active account with a password; it was since removed or changed.
        await db.rollback()
        logger.info("Password reset refused", extra={"reason": "the account no longer takes a password"})
        raise email_codes.CodeRejected(REJECTED)
    try:
        user.password = await run_in_threadpool(hashpassword, new_password)
        # Every device is signed out: access tokens carry the version, and the refresh token is dropped.
        user.token_version = (user.token_version or 1) + 1
        user.refresh_jti = None
        record_audit(db, entity_type="user", entity_id=user.id, action="password_reset")
        now = _now()
        await account_emails.queue(db, to=email, kind="password_changed",
                                   data={"email": email, "when": f"{now.day} {now:%B %Y} at {now:%H:%M} UTC"})
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Password reset failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to change the password") from exc
    logger.info("Password reset with an emailed code", extra={"user_id": str(user.id)})
    await line_queue.ring_account_emails()
    return {"message": CHANGED}
