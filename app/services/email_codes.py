"""The 6-digit codes FumiSync emails: to finish signing up, and to reset a password.

The owner's rules (2026-12-08): a code is 6 digits, works once, and dies after 10 minutes or 5
wrong tries. One address gets at most one email of a purpose a minute, and 5 an hour. A new
code replaces the last: only the newest works.

Only a keyed hash of the code is saved (security.encryption.hash_lookup, keyed with HASH_KEY,
and tied to the purpose and the address), so the database alone cannot tell anyone a code.
"""
import hmac
import math
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.infrastructure.transaction_lock import hold_until_commit
from app.models.entities import EmailCode
from app.security.encryption import hash_lookup
from app.services.clinic_health import as_utc
from app.services.errors import InvalidRequest, TooManyRequests

SIGNUP = "signup"
PASSWORD_RESET = "password_reset"

CODE_DIGITS = 6
CODE_LIFETIME = timedelta(minutes=10)
MAX_WRONG_TRIES = 5
RESEND_AFTER = timedelta(seconds=60)
SENDS_PER_HOUR = 5
HOUR = timedelta(hours=1)

WRONG_CODE = "That code is wrong. Check the newest email from FumiSync and try again."
NO_CODE = "This code is wrong or no longer works. Ask for a new code."
EXPIRED = "This code has expired. Ask for a new code."
TOO_MANY_WRONG = "Too many wrong codes. Ask for a new code."


class CodeRejected(InvalidRequest):
    """The code is wrong, expired or used (HTTP 400)."""


class TooManyCodes(TooManyRequests):
    """Another email to this address would break the minute or hour limit (HTTP 429)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(purpose: str, email: str, code: str) -> str:
    return hash_lookup(f"email-code:{purpose}:{email}:{code}")


async def _row(db, purpose: str, email: str) -> EmailCode | None:
    """The address's row for this purpose, held by this transaction: two requests for the same
    address take turns, so neither counts a send or a wrong try the other cannot see."""
    await hold_until_commit(db, f"email-code:{purpose}:{email}")
    return await db.scalar(select(EmailCode).where(EmailCode.purpose == purpose, EmailCode.email == email)
                           .with_for_update().execution_options(populate_existing=True).limit(1))


async def take_send_slot(db, *, purpose: str, email: str) -> EmailCode:
    """Count one more email of this purpose to this address, or raise TooManyCodes. Joins the
    caller's transaction: the count is saved with the email, or not at all."""
    now = _now()
    row = await _row(db, purpose, email)
    if row is None:
        row = EmailCode(purpose=purpose, email=email, wrong_tries=0, sends=0)
        db.add(row)
    if row.last_sent_at is not None and now - as_utc(row.last_sent_at) < RESEND_AFTER:
        wait = RESEND_AFTER - (now - as_utc(row.last_sent_at))
        raise TooManyCodes(f"Please wait {math.ceil(wait.total_seconds())} seconds before asking for "
                           "another code.")
    if row.window_started_at is None or now - as_utc(row.window_started_at) >= HOUR:
        row.window_started_at, row.sends = now, 0
    if row.sends >= SENDS_PER_HOUR:
        wait = HOUR - (now - as_utc(row.window_started_at))
        raise TooManyCodes(f"Too many codes asked for. Try again in {math.ceil(wait.total_seconds() / 60)} "
                           "minutes.")
    row.sends += 1
    row.last_sent_at = now
    return row


async def issue_code(db, *, purpose: str, email: str) -> str:
    """A new code for the address (the last one stops working), counted as a send. Returns the
    code itself, for the email; the caller saves the email in the same commit."""
    row = await take_send_slot(db, purpose=purpose, email=email)
    code = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
    row.code_hash = _hash(purpose, email, code)
    row.expires_at = _now() + CODE_LIFETIME
    row.wrong_tries = 0
    return code


async def check_code(db, *, purpose: str, email: str, code: str) -> None:
    """Accept the code, which is then used up (saved with the caller's commit), or raise.

    A wrong code counts against the code, and that count is committed before the error is
    raised: call this before making any change of your own."""
    row = await _row(db, purpose, email)
    now = _now()  # once the row is ours: a code that expired while we waited for it is expired (Codex, 2026-12-09)
    if row is None or row.code_hash is None or row.expires_at is None:
        await db.rollback()
        raise CodeRejected(NO_CODE)
    if as_utc(row.expires_at) <= now:
        await db.rollback()
        raise CodeRejected(EXPIRED)
    if not hmac.compare_digest(row.code_hash, _hash(purpose, email, code)):
        row.wrong_tries += 1
        dead = row.wrong_tries >= MAX_WRONG_TRIES
        if dead:
            row.code_hash, row.expires_at = None, None
        await db.commit()
        if dead:
            raise TooManyRequests(TOO_MANY_WRONG)
        raise CodeRejected(WRONG_CODE)
    row.code_hash, row.expires_at = None, None  # it works once


async def forget(db, *, purpose: str, email: str) -> None:
    """Kill the address's code for this purpose (a Google sign-up made it unneeded). The send
    counts stay, so the limits still hold."""
    row = await _row(db, purpose, email)
    if row is not None:
        row.code_hash, row.expires_at = None, None
