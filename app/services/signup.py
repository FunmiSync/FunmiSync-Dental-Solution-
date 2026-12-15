"""Signing up with an email and password: no code, no account (owner, 2026-12-08).

1. start: the form's name, email and password are kept as a pending sign-up, and a 6-digit
   code is emailed (saved in the outbox with it; the worker sends it). No user exists yet.
2. verify: the right code, with the password typed at step 1, creates the user. The password
   is asked again because anyone can start a sign-up for any email: without it, someone who
   signed up again with the same email and their own password would get the account when the
   real owner typed the code.
3. A pending sign-up no longer counts after a day; a Google sign-up with that email (Google has
   proved it) replaces it at once.

Logging in with a pending sign-up's email and password answers "finish signing up" and emails a
new code (remind_on_login). Existing accounts, and Google sign-ups, count as verified.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Sequence

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.infrastructure import line_queue
from app.infrastructure.transaction_lock import hold_until_commit
from app.models.entities import EmailCode, PendingSignup, Users
from app.schemas.api import agreement_in
from app.security.oauth2 import hashpassword, verify_password
from app.services import account_emails, email_codes
from app.services.agreements import NOT_SEEN, Seen, Signer, add_personal
from app.services.audit_logs import record_audit
from app.services.clinic_health import as_utc
from app.services.errors import InvalidRequest, OperationFailed, PermissionDenied, ServiceError

logger = logging.getLogger(__name__)

PENDING_FOR = timedelta(hours=24)
ALREADY_REGISTERED = "User with this email already exist"
NOT_PENDING = "No sign-up is waiting for this email: it has expired, or was finished. Sign up again."
CHANGED_SINCE = ("This sign-up was started again since, with another password. Sign up again to get a new "
                 "code.")


class SignupConflict(InvalidRequest):
    """The email already has an account (HTTP 400), as registration.RegistrationConflict."""


class EmailNotVerified(PermissionDenied):
    """Logged in with a sign-up that still waits for its code (HTTP 403): show the code screen."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _started(email: str, message: str) -> dict:
    return {"message": message, "email": email,
            "code_expires_in": int(email_codes.CODE_LIFETIME.total_seconds()),
            "resend_after": int(email_codes.RESEND_AFTER.total_seconds())}


async def _pending(db, email: str) -> PendingSignup | None:
    """The email's pending sign-up, held by this transaction; None when there is none or it is
    more than a day old."""
    await hold_until_commit(db, f"signup:{email}")
    pending = await db.scalar(select(PendingSignup).where(PendingSignup.email == email)
                              .with_for_update().execution_options(populate_existing=True).limit(1))
    return pending if pending is not None and as_utc(pending.expires_at) > _now() else None


async def _email_code(db, *, email: str, name: str) -> None:
    """A new sign-up code, and its email in the outbox (replacing an older one still waiting)."""
    code = await email_codes.issue_code(db, purpose=email_codes.SIGNUP, email=email)
    await account_emails.queue(db, to=email, kind="signup_code", data={"name": name, "code": code},
                               expires_at=_now() + email_codes.CODE_LIFETIME, replace_key="signup_code")


async def start(db, *, full_name: str, email: str, password: str) -> dict:
    email = email.strip().lower()
    if await db.scalar(select(Users.id).where(Users.email == email).limit(1)):
        raise SignupConflict(ALREADY_REGISTERED)
    # bcrypt is ~0.25 s of CPU; keep it off the event loop, and before any row is held.
    password_hash = await run_in_threadpool(hashpassword, password)
    try:
        pending = await _pending(db, email)
        if pending is None:
            # One more than a day old is started afresh.
            await db.execute(delete(PendingSignup).where(PendingSignup.email == email)
                             .execution_options(synchronize_session=False))
            pending = PendingSignup(email=email)
            db.add(pending)
        pending.full_name, pending.password = full_name, password_hash
        pending.expires_at = _now() + PENDING_FOR
        await _email_code(db, email=email, name=full_name)
        await db.commit()
    except ServiceError:
        await db.rollback()  # too many codes: nothing changes, the last code still works
        raise
    except IntegrityError as exc:
        await db.rollback()  # the same email started at the same moment (the lock prevents it on PostgreSQL)
        raise SignupConflict("This email is being signed up at the same moment. Try again.") from exc
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Sign-up failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to register user") from exc
    await line_queue.ring_account_emails()
    return _started(email, f"We sent a 6-digit code to {email}. Enter it to finish signing up.")


async def verify(db, *, email: str, code: str, password: str, agreements: Sequence[agreement_in] = (),
                 seen: Seen = NOT_SEEN) -> Users:
    """Create the user from the pending sign-up, once the code is right. Raises CodeRejected
    (wrong or expired code), TooManyRequests (too many wrong codes), InvalidRequest. agreements:
    the Terms of Service and Privacy Policy ticked on the sign-up form, saved with the account."""
    email = email.strip().lower()
    # Locks in the order start takes them (the sign-up, then its code), so the two never wait
    # on each other.
    pending = await _pending(db, email)
    if pending is None:  # never started, a Google sign-up took the email, or the day ran out
        await db.rollback()
        raise InvalidRequest(NOT_PENDING)
    await email_codes.check_code(db, purpose=email_codes.SIGNUP, email=email, code=code)
    if not await run_in_threadpool(verify_password, password, hashed_password=pending.password):
        await db.commit()
        raise InvalidRequest(CHANGED_SINCE)
    if await db.scalar(select(Users.id).where(Users.email == email).limit(1)):
        await db.delete(pending)
        await db.commit()
        raise SignupConflict(ALREADY_REGISTERED)
    user = Users(full_name=pending.full_name, email=email, password=pending.password)
    try:
        db.add(user)
        await db.flush()
        record_audit(db, entity_type="user", entity_id=user.id, action="register")
        await add_personal(db, signer=Signer(user_id=user.id, name=user.full_name, email=email),
                           documents=agreements, seen=seen)
        await db.delete(pending)
        await db.commit()
        await db.refresh(user)
    except IntegrityError as exc:
        await db.rollback()
        raise SignupConflict(ALREADY_REGISTERED) from exc
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Sign-up verification failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to register user") from exc
    logger.info("User signed up and verified their email", extra={"user_id": str(user.id)})
    return user


async def resend(db, *, email: str) -> dict:
    """A new code for a pending sign-up. The same answer whether or not one is pending; the
    minute and hour limits still answer 429."""
    email = email.strip().lower()
    answer = _started(email, f"If a sign-up is waiting for {email}, we sent it a new code.")
    try:
        pending = await _pending(db, email)
        if pending is None:
            await db.rollback()
            return answer
        await _email_code(db, email=email, name=pending.full_name)
        await db.commit()
    except ServiceError:
        await db.rollback()
        raise
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("Sign-up code resend failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to send a new code") from exc
    await line_queue.ring_account_emails()
    return answer


async def remind_on_login(db, *, email: str, password: str) -> None:
    """At login, for an email with no account. When a sign-up waits for it with this password,
    email a new code (unless one went less than a minute ago, or the hour's are used up: the
    last one then still works) and raise EmailNotVerified. Otherwise return: a failed login."""
    pending = await db.scalar(select(PendingSignup).where(PendingSignup.email == email).limit(1))
    if pending is None or as_utc(pending.expires_at) <= _now():
        return
    if not await run_in_threadpool(verify_password, password, hashed_password=pending.password):
        return
    sent = False
    try:
        pending = await _pending(db, email)
        if pending is not None:
            await _email_code(db, email=email, name=pending.full_name)
            await db.commit()
            sent = True
    except ServiceError:
        await db.rollback()  # too soon or too many: the last code still works
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Could not email a new sign-up code at login")
    if sent:
        await line_queue.ring_account_emails()
    raise EmailNotVerified(f"Finish signing up: enter the 6-digit code we emailed to {email}.")


async def forget_pending(db, *, email: str) -> None:
    """Google has proved the email is this person's: a sign-up waiting for it, and its code, are
    dropped. Joins the caller's transaction."""
    await hold_until_commit(db, f"signup:{email}")
    await db.execute(delete(PendingSignup).where(PendingSignup.email == email)
                     .execution_options(synchronize_session=False))
    await email_codes.forget(db, purpose=email_codes.SIGNUP, email=email)


async def drop_expired(db) -> None:
    """Forget sign-ups more than a day old, and codes with nothing left to guard (dead, and
    their hour's count over). The sweep's."""
    now = _now()
    await db.execute(delete(PendingSignup).where(PendingSignup.expires_at <= now)
                     .execution_options(synchronize_session=False))
    hour_ago = now - email_codes.HOUR
    await db.execute(delete(EmailCode).where(EmailCode.code_hash.is_(None) | (EmailCode.expires_at <= now),
                                             EmailCode.window_started_at <= hour_ago,
                                             EmailCode.last_sent_at <= hour_ago)
                     .execution_options(synchronize_session=False))
    await db.commit()
