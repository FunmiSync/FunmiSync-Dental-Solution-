"""Stopping what a clinic's old dental-system keys set up, after new keys are saved (Codex review,
2026-12-09).

A sending belongs to the key that made it (OpenDental: a subscription, to its customer key), and
only that key can stop it. Until it is stopped, it keeps delivering with the old key, which the
webhook now refuses, and the dental system keeps trying again (OpenDental re-reads the changes it
still owes at each try). Stopped only right after the keys were saved, a dental system that was
down then would keep it for good: the old keys were gone.

So the old keys are kept, encrypted, in the same commit as the new ones: one row per address
they deliver to (PracticeSendingCleanup), removed once the stop is done. The same list keeps a
stop owed with the clinic's saved keys when its own sending must stop after a setup whose answer
was lost: its computer removed (practice_changes.computer_removed), the clinic switched off, or its
DSO's sending taking over (practice_changes.owe_stop_if_unconfirmed). Not marked connected,
nothing else would stop it. It is tried at once (practice_changes.after_new_keys, and the
switch-off's job), then by the worker's sweep: an hour later when the system
could not be reached, minutes later when it was busy. A row is dropped without stopping
anything when its keys can no longer be used (the system refuses them, or they cannot be read):
nothing can stop that sending, and its deliveries are refused anyway. After GIVE_UP_AFTER, the
row is dropped and an error logged: keys unused that long are past stopping anything.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import or_, select

from app.domain.errors import CredentialsRejected, ProviderBusy
from app.integrations.practice.registry import practice_feed_for, practice_keys
from app.models.entities import DsoPracticeFeed, PracticeSendingCleanup, RegisteredClinics, shared_database_of
from app.services.clinic_connections import PRACTICE
from app.security.encryption import decode_json_secret, encrypt_json_secret
from app.services.practice_sending import BUSY_RETRY, CANNOT_ASK, RETRY_AFTER, now as _now, shared_changes_url, stop_sending

logger = logging.getLogger(__name__)

GIVE_UP_AFTER = timedelta(days=14)
SWEEP_LIMIT = 20  # rows tried per sweep


async def remember(db, clinic_id: UUID, *, url: str, keys: dict) -> None:
    """Keep keys no longer saved, to stop what they deliver to url. Saved by the caller's commit
    (the one saving the new keys, or dropping an answer about the old ones). Once per clinic,
    address and keys."""
    kept = [row for row in db.new if isinstance(row, PracticeSendingCleanup)]
    kept += list(await db.scalars(select(PracticeSendingCleanup).where(
        PracticeSendingCleanup.clinic_id == clinic_id, PracticeSendingCleanup.url == url)))
    if any(row.clinic_id == clinic_id and row.url == url and decode_json_secret(row.keys) == keys for row in kept):
        return
    db.add(PracticeSendingCleanup(clinic_id=clinic_id, url=url, keys=encrypt_json_secret(keys), created_at=_now()))


async def owes(db, clinic_id: UUID) -> bool:
    """The clinic owes at least one stop."""
    return await db.scalar(select(PracticeSendingCleanup.id).where(PracticeSendingCleanup.clinic_id == clinic_id)
                           .limit(1)) is not None


async def run_for_clinic(db, clinic_id: UUID) -> bool:
    """Try every stop the clinic owes now (right after new keys were saved). True when none is
    left."""
    rows = list(await db.scalars(select(PracticeSendingCleanup.id)
                                 .where(PracticeSendingCleanup.clinic_id == clinic_id)
                                 .order_by(PracticeSendingCleanup.created_at)))
    await db.commit()
    done = [await _try(db, row_id) for row_id in rows]
    return all(done)


async def run_due(db, *, now: datetime, deadline: float) -> int:
    """The sweep's part: try the stops that are due. How many were done."""
    rows = list(await db.scalars(select(PracticeSendingCleanup.id).where(
        or_(PracticeSendingCleanup.next_try_at.is_(None), PracticeSendingCleanup.next_try_at <= now))
        .order_by(PracticeSendingCleanup.next_try_at.asc().nulls_first()).limit(SWEEP_LIMIT)))
    await db.commit()
    done = 0
    for row_id in rows:
        if time.monotonic() > deadline:
            break
        done += await _try(db, row_id)
    return done


async def _try(db, row_id: UUID) -> bool:
    """Stop what the row's keys deliver to its address. True when the row is gone (stopped, or
    past stopping); False when it is tried again later."""
    row = await db.get(PracticeSendingCleanup, row_id, populate_existing=True)
    if row is None:
        await db.commit()
        return True
    clinic = await db.get(RegisteredClinics, row.clinic_id, populate_existing=True)
    keys = decode_json_secret(row.keys)
    log = {"clinic_id": str(row.clinic_id), "attempts": row.attempts}
    if clinic is None or keys is None:
        return await _drop(db, row_id, "The old keys can no longer be read", log)
    if keys == practice_keys(clinic) and await _in_use_again(db, clinic, row.url):
        # The clinic went back to these keys: what they set up is its sending again.
        return await _drop(db, row_id, None, log)
    created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc)
    if _now() - created > GIVE_UP_AFTER:
        logger.error("Gave up stopping what a clinic's old dental-system keys set up", extra=log)
        return await _drop(db, row_id, None, log)
    try:
        # A stop is the one call a switched-off clinic may make.
        feed = practice_feed_for(clinic, keys=keys, allow_switched_off=True)
    except (LookupError, CredentialsRejected):
        feed = None
    if feed is None:
        return await _drop(db, row_id, "The old keys cannot be used to stop their sending", log)
    url = row.url
    await db.commit()  # end the read transaction: nothing waits on the dental system inside one
    try:
        stopped = await stop_sending(db, feed, url=url)
    except CredentialsRejected:
        return await _drop(db, row_id, "The dental system no longer takes the old keys", log)
    except ProviderBusy:
        return await _later(db, row_id, BUSY_RETRY)
    except CANNOT_ASK as exc:
        logger.warning("The dental system could not be asked to stop what the old keys set up",
                       extra={**log, "error": type(exc).__name__})
        return await _later(db, row_id, RETRY_AFTER)
    logger.info("The dental system stopped what the old keys set up", extra={**log, "stopped": stopped})
    return await _drop(db, row_id, None, log)


async def _in_use_again(db, clinic: RegisteredClinics, url: str) -> bool:
    """These keys are the clinic's saved keys: is what they set up at url its sending now? At its
    DSO's, while the DSO's sending uses this clinic's keys (moving it is the DSO's sending's own
    work: shared_practice_changes). At its own address, while the clinic is switched on, its DSO
    does not send for it, and a computer is typed; otherwise the stop owed with its saved keys is
    made (practice_changes.computer_removed, owe_stop_if_unconfirmed)."""
    if clinic.dso_id is not None:
        feed = await db.scalar(select(DsoPracticeFeed).where(DsoPracticeFeed.dso_id == clinic.dso_id).limit(1))
        if feed is not None and url == shared_changes_url(clinic.dso_id, feed.provider):
            return feed.sender_clinic_id == clinic.id
    practice = clinic.connection(PRACTICE)
    return (not clinic.is_disabled and shared_database_of(clinic) is None and practice is not None
            and practice.computer_name is not None)


async def _drop(db, row_id: UUID, why: str | None, log: dict) -> bool:
    if why is not None:
        logger.warning(why, extra=log)
    row = await db.get(PracticeSendingCleanup, row_id)
    if row is not None:
        await db.delete(row)
    await db.commit()
    return True


async def _later(db, row_id: UUID, wait: timedelta) -> bool:
    row = await db.get(PracticeSendingCleanup, row_id, populate_existing=True, with_for_update=True)
    if row is not None:
        row.attempts += 1
        row.next_try_at = _now() + wait
    await db.commit()
    return False
