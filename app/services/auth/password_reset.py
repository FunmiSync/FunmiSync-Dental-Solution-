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

Signed in (Settings > Security), the account is the one signed in, never an email typed in the
page (owner, 2026-12-16: the page sent a code to any address typed in it, and changed that
address's account). send_my_code sends the code to that account's own email and answers with it
masked; change_my_password checks it against that email. Its refusals say what is wrong: the
person is signed in, so there is no account's existence to keep private.
"""
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.domain.masked_email import masked_email
from app.infrastructure import line_queue
from app.models.entities import Users
from app.security.oauth2 import hashpassword
from app.services import account_emails, email_codes
from app.services.audit_logs import record_audit
from app.services.errors import InvalidRequest, OperationFailed, ServiceError, TooManyRequests

logger = logging.getLogger(__name__)

SENT = "If an account uses this email, we sent it what it needs to reset the password."
CHANGED = "Password changed. Log in with your new password."
REJECTED = "That code is wrong or has expired. Use the newest code we sent, or ask for a new one."
REPLACE_KEY = "password_reset"
GOOGLE_ACCOUNT = ("This account signs in with Google, so it has no FumiSync password. Change your Google "
                  "password in your Google account.")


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
    await _set_password(db, user, new_password, action="password_reset")
    logger.info("Password reset with an emailed code", extra={"user_id": str(user.id)})
    return {"message": CHANGED}


# ------------------------------------------------------------------ signed in (Settings > Security)

async def send_my_code(db, *, user_id) -> dict:
    """A code to the signed-in account's own email. Past the limits (one a minute, five an hour),
    TooManyCodes says how long to wait."""
    user = await _taking_a_password(db, user_id)
    email = user.email.strip().lower()
    try:
        code = await email_codes.issue_code(db, purpose=email_codes.PASSWORD_RESET, email=email)
        await account_emails.queue(db, to=email, kind="password_reset_code", data={"email": email, "code": code},
                                   expires_at=_now() + email_codes.CODE_LIFETIME, replace_key=REPLACE_KEY)
        await db.commit()
    except ServiceError:
        await db.rollback()
        raise
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Password code request failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to send a code") from exc
    await line_queue.ring_account_emails()
    sent_to = masked_email(email)
    return {"message": f"We sent a 6-digit code to {sent_to}.", "sent_to": sent_to}


async def change_my_password(db, *, user_id, code: str, new_password: str) -> dict:
    """The signed-in account's new password, with the code its own email got. Signs it out on every
    device, this one too, and emails it that the password changed."""
    user = await _taking_a_password(db, user_id)
    email = user.email.strip().lower()
    try:
        await email_codes.check_code(db, purpose=email_codes.PASSWORD_RESET, email=email, code=code)
    except (email_codes.CodeRejected, TooManyRequests):
        logger.info("Password change refused", extra={"user_id": str(user_id)})  # the row is expired now
        raise
    user = await db.scalar(select(Users).where(Users.id == user_id).with_for_update()
                           .execution_options(populate_existing=True))
    if user is None or not user.is_active or user.auth_provider == "google":
        await db.rollback()
        raise InvalidRequest(GOOGLE_ACCOUNT if user is not None and user.auth_provider == "google"
                             else "This account can no longer change its password.")
    await _set_password(db, user, new_password, action="password_changed")
    logger.info("Password changed in the settings", extra={"user_id": str(user.id)})
    return {"message": CHANGED}


async def _taking_a_password(db, user_id) -> Users:
    """The signed-in account, read again: one that signs in with Google has no password here."""
    user = await db.get(Users, user_id, populate_existing=True)
    if user is None or not user.is_active:
        raise InvalidRequest("This account can no longer change its password.")
    if user.auth_provider == "google":
        raise InvalidRequest(GOOGLE_ACCOUNT)
    return user


async def _set_password(db, user: Users, new_password: str, *, action: str) -> None:
    """The caller holds the user's row lock. Signs the account out everywhere and emails it."""
    email = user.email.strip().lower()
    try:
        user.password = await run_in_threadpool(hashpassword, new_password)
        # Every device is signed out: access tokens carry the version, and the refresh token is dropped.
        user.token_version = (user.token_version or 1) + 1
        user.refresh_jti = None
        record_audit(db, entity_type="user", entity_id=user.id, action=action)
        now = _now()
        await account_emails.queue(db, to=email, kind="password_changed",
                                   data={"email": email, "when": f"{now.day} {now:%B %Y} at {now:%H:%M} UTC"})
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Password change failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to change the password") from exc
    await line_queue.ring_account_emails()
