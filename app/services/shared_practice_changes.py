"""A DSO whose clinics share one dental-system database: its changes, sent once for all of them
(owner, 2026-12-08).

The DSO says so when it registers, or its owner later on the DSO's settings
(Dso.shares_practice_database). FumiSync then sets up ONE sending for the database
(dso_practice_feeds), from the one computer the DSO typed, to the DSO's own address
(shared_changes_url). Each change names its clinic (OpenDental: ClinicNum), and the webhook
gives it to the DSO's clinic registered with that number, which syncs it to its own CRM
(practice_webhook_service.accept_shared_practice_changes). A change is dropped when its clinic
is not registered with FumiSync, is switched off, or has not finished its first load: a clinic
added later starts taking its changes once its first load is done, and the others never stop.

Each clinic keeps its own keys (owner: the customer key is always the clinic's own). The sending
is set up with one clinic's keys (sender_clinic_id), and the webhook takes that clinic's key
only. The sender is the first clinic whose first load finished. It stays the sender while it
can be (switched on, its keys saved); when it cannot, the sending is stopped with its keys and
set up again with the next clinic's, so the database never sends everything twice. New keys for
the sender: what its old keys set up is stopped with them (practice_cleanups, which keeps them
until it is done), and the sending set up again with the new ones.

What it sets up starts where the database owes its changes from, as a clinic's own sending does
(practice_changes): the first clinic's first load, then the system's own record of what it
delivered. The clinics may be in different time zones, and FumiSync cannot know which one the
database's server keeps: a start is read on the clock furthest behind, and what the system
says it delivered on the clock furthest ahead. A change may then come twice (the second is
dropped as nothing to do), but none is skipped.

The worker's sweep looks after it as it does a clinic's own (practice_changes.look_after_changes):
again a day later when connected, an hour later when there is a problem, minutes later when the
system was busy; at once when its sender was switched off (stop_soon).

No dental system is asked inside a database transaction: each call is made between commits.
This module never imports practice_changes, which hands a sharing DSO's clinics over to it.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, or_, select

from app.domain.errors import CredentialsRejected, ProviderBusy
from app.infrastructure.pacer import bulk_work
from app.integrations.crm.registry import crm_name
from app.integrations.practice.registry import practice_feed_for, practice_keys, practice_system_name, system_name
from app.models.entities import ClinicIntegrations, Dso, DsoPracticeFeed, RegisteredClinics
from app.services import practice_cleanups
from app.services.audit_logs import FUMISYNC, record_event
from app.services.clinic_connections import PRACTICE, is_complete
from app.services.practice_sending import (
    BUSY_RETRY, CANNOT_ASK, CONNECTED, CONNECTING, NO_COMPUTER, PROBLEM, RETRY_AFTER, WAITING_FOR_FIRST_LOAD, Outcome,
    ask_to_send, from_system_clock, next_look, now as _now, on_system_clock, shared_changes_url, stop_sending,
)

logger = logging.getLogger(__name__)

SWEEP_LIMIT = 10  # DSOs looked at per sweep


async def feed_of(db, dso_id: UUID, *, lock: bool = False) -> DsoPracticeFeed | None:
    """The DSO's sending, read fresh (lock: held until the next commit)."""
    query = (select(DsoPracticeFeed).where(DsoPracticeFeed.dso_id == dso_id).limit(1)
             .execution_options(populate_existing=True))
    return await db.scalar(query.with_for_update() if lock else query)


async def shares(db, dso_id: UUID) -> bool:
    return bool(await db.scalar(select(Dso.shares_practice_database).where(Dso.id == dso_id)))


async def dso_clinics(db, dso_id: UUID) -> list[RegisteredClinics]:
    """The DSO's clinics, read fresh, in the order they were registered."""
    return list(await db.scalars(
        select(RegisteredClinics).where(RegisteredClinics.dso_id == dso_id)
        .order_by(RegisteredClinics.created_at, RegisteredClinics.id).execution_options(populate_existing=True)))


def takes_changes(clinic: RegisteredClinics, provider: str) -> bool:
    """The clinic takes the shared database's changes: switched on, on this dental system, and its
    first load finished."""
    practice = clinic.connection(PRACTICE)
    return (not clinic.is_disabled and practice is not None and practice.provider == provider
            and practice.first_load_done_at is not None)


def _pick_sender(feed: DsoPracticeFeed, clinics: list[RegisteredClinics]) -> RegisteredClinics | None:
    """Whose keys the sending uses: the current sender while it can be, else the clinic whose first
    load finished first. None: no clinic that takes changes has keys FumiSync can use."""
    able = [clinic for clinic in clinics if takes_changes(clinic, feed.provider) and is_complete(clinic.connection(PRACTICE))]
    current = next((clinic for clinic in able if clinic.id == feed.sender_clinic_id), None)
    return current or min(able, key=lambda clinic: clinic.connection(PRACTICE).first_load_done_at, default=None)


def _start(clinics: list[RegisteredClinics], owed_from: datetime | None) -> datetime | None:
    """Where what is set up starts, on the database's clock: the clinics' clock furthest behind."""
    if owed_from is None or not clinics:
        return None
    return min(on_system_clock(clinic, owed_from) for clinic in clinics)


def _owed_from(clinics: list[RegisteredClinics], delivered_until: datetime) -> datetime:
    """What the system says it delivered (on its own clock), as an exact moment: read on the
    clinics' clock furthest ahead, the earliest moment it can be."""
    return min(from_system_clock(clinic, delivered_until) for clinic in clinics)


# ------------------------------------------------------------------ connecting

async def connect(db, dso_id: UUID) -> Outcome | None:
    """Set up the DSO's one sending, if it is time: the DSO shares its database, a computer is
    typed, and at least one of its clinics takes changes. When it is no longer time, what was set
    up is stopped. None when nothing was asked. Safe to repeat: what is already right is left."""
    feed = await feed_of(db, dso_id)
    if feed is None:
        await db.commit()
        return None
    clinics = await dso_clinics(db, dso_id)
    wanted = await shares(db, dso_id) and feed.computer_name
    if not (wanted and any(takes_changes(clinic, feed.provider) for clinic in clinics)):
        if feed.changes_connected_at is not None or feed.sender_clinic_id is not None:
            # When no clinic is left to take changes (the last one was switched off), the DSO's
            # log says so; a stop the DSO asked for is in its log already.
            await disconnect(db, dso_id, log=_nobody_left(feed.provider) if wanted else None)
        else:
            await db.commit()
        return None
    computer, system = feed.computer_name, system_name(feed.provider)
    sender = _pick_sender(feed, clinics)
    if sender is None:
        outcome = Outcome(False, f"None of the DSO's clinics has {system} keys FumiSync can use. Save them again on "
                                 "a clinic's settings page.")
        await _save(db, dso_id, computer=computer, clinics=clinics, outcome=outcome)
        return outcome
    if feed.sender_clinic_id != sender.id:
        old = next((clinic for clinic in clinics if clinic.id == feed.sender_clinic_id), None)
        if old is not None:
            # Set up with keys that can no longer be used: stopped with them first, or the
            # database would send everything twice.
            stopped = await _stop_sent_with(db, dso_id, old, feed.provider)
            if not stopped:
                await _retry(db, dso_id, busy=stopped is None)
                return Outcome(None, busy=stopped is None)
        await _new_sender(db, dso_id, sender, system=system)
    try:
        adapter = practice_feed_for(sender)
    except LookupError:
        adapter = None
    except CredentialsRejected:
        outcome = Outcome(False, f"{sender.clinic_name}'s {system} keys cannot be read. Save them again on that "
                                 "clinic's settings page.")
        await _save(db, dso_id, computer=computer, clinics=clinics, outcome=outcome)
        return outcome
    if adapter is None:
        outcome = Outcome(False, f"FumiSync cannot tell {system} where to send its changes.")
        await _save(db, dso_id, computer=computer, clinics=clinics, outcome=outcome)
        return outcome
    url, start = shared_changes_url(dso_id, feed.provider), _start(clinics, feed.changes_owed_from)
    used = (sender.id, practice_keys(sender))  # its answer is kept only while they still send it
    await db.commit()  # end the read transaction: nothing waits on the dental system inside one
    outcome = await ask_to_send(
        db, adapter, url=url, computer=computer, system=system, clinic_id=sender.id, start=start,
        keys_refused=f"{system} refused {sender.clinic_name}'s keys. Save them again on that clinic's settings page.")
    await _save(db, dso_id, computer=computer, clinics=clinics, outcome=outcome, used=used)
    return outcome


def _nobody_left(provider: str) -> str:
    """The DSO's log, when its sending stops because none of its clinics takes changes now."""
    return f"Stopped {system_name(provider)} sending your clinics' changes: no clinic takes them now"


async def _new_sender(db, dso_id: UUID, sender: RegisteredClinics, *, system: str) -> None:
    """Saved before the system is asked: what it sends with these keys is taken from then on.
    A move from another clinic's keys (its sender was switched off, or lost its keys) is in the
    DSO's log, once: read under the lock, a move another process already made is not logged
    again (owner, 2026-12-09)."""
    feed = await feed_of(db, dso_id, lock=True)
    if feed is not None:
        old = feed.sender_clinic_id
        if old is not None and old != sender.id:
            old_name = await db.scalar(select(RegisteredClinics.clinic_name).where(RegisteredClinics.id == old))
            record_event(db, by=FUMISYNC, action="shared_sending_moved", category="settings",
                         summary=f"Moved {system}'s sending of your clinics' changes from {old_name}'s keys to "
                                 f"{sender.clinic_name}'s", target=sender.clinic_name,
                         dso_id=dso_id, entity_type="dso", entity_id=dso_id)
        feed.sender_clinic_id = sender.id
        feed.changes_connected_at = None
    await db.commit()


async def _save(db, dso_id: UUID, *, computer: str, clinics: list[RegisteredClinics], outcome: Outcome,
                used: tuple[UUID, dict] | None = None) -> None:
    """Keep what the system answered. Read again, locked: if the computer, the sender, or the
    sender's keys (used: the clinic and keys the system was asked with) were changed while the
    system was asked, this answer is about what was, not what is (Codex review, 2026-12-09).
    Kept, it would mark the new keys connected for a day while nothing sends with them, for every
    clinic of the DSO. It is dropped and the sending left due at the next sweep, and what the keys
    used may have set up is owed a stop with them (practice_cleanups)."""
    feed = await feed_of(db, dso_id, lock=True)
    if feed is None:
        await db.commit()
        return
    if used is not None:
        sender_id, keys = used
        sender = await db.get(RegisteredClinics, sender_id, populate_existing=True)
        moved = feed.sender_clinic_id != sender_id or sender is None or practice_keys(sender) != keys
    else:
        moved = False
    if feed.computer_name != computer or moved:
        if moved and sender is not None and keys.get("customer_key"):  # a clinic since deleted took its keys along
            await practice_cleanups.remember(db, sender_id, url=shared_changes_url(dso_id, feed.provider), keys=keys)
        feed.changes_check_at = None
        await db.commit()
        return
    now = _now()
    if outcome.connected is not None:
        feed.changes_problem = outcome.problem
        feed.changes_connected_at = (feed.changes_connected_at or now) if outcome.connected else None
        if outcome.connected and outcome.delivered_until is not None:
            feed.changes_owed_from = _owed_from(clinics, outcome.delivered_until)
    feed.changes_check_at = next_look(outcome, now)
    await db.commit()


async def disconnect(db, dso_id: UUID, *, log: str | None = None) -> bool:
    """Stop the DSO's sending. True when it stopped, or there was nothing to stop. A stop on
    purpose: set up again later, it starts from then. log: what the DSO's log says once it has
    stopped (only by the process that stops it, read under the lock)."""
    feed = await feed_of(db, dso_id)
    sender = await db.get(RegisteredClinics, feed.sender_clinic_id, populate_existing=True) \
        if feed is not None and feed.sender_clinic_id is not None else None
    if sender is not None:
        stopped = await _stop_sent_with(db, dso_id, sender, feed.provider)
        if not stopped:
            await _retry(db, dso_id, busy=stopped is None)
            return False
    feed = await feed_of(db, dso_id, lock=True)
    if feed is not None:
        if log and feed.sender_clinic_id is not None:
            record_event(db, by=FUMISYNC, action="shared_sending_stopped", category="settings", summary=log,
                         dso_id=dso_id, entity_type="dso", entity_id=dso_id)
        feed.changes_connected_at = feed.changes_problem = feed.changes_check_at = None
        feed.changes_owed_from = feed.sender_clinic_id = None
    await db.commit()
    return True


async def _stop_sent_with(db, dso_id: UUID, clinic: RegisteredClinics, provider: str) -> bool | None:
    """Stop what the clinic's saved keys set up at the DSO's address (what its old keys set up is
    practice_cleanups'). True:
    stopped, or nothing FumiSync can stop; None: the system was busy; False: it could not be
    reached. Keys that cannot be used are past stopping, and their deliveries are refused anyway
    (the webhook takes the sender's saved key only): the sending moves on without them."""
    url = shared_changes_url(dso_id, provider)
    log = {"dso_id": str(dso_id), "clinic_id": str(clinic.id)}
    try:
        adapter = practice_feed_for(clinic, allow_switched_off=True)
    except (LookupError, CredentialsRejected):
        adapter = None
    await db.commit()
    if adapter is None:
        logger.warning("The DSO's sending cannot be stopped with this clinic's keys", extra=log)
        return True
    try:
        stopped = await stop_sending(db, adapter, url=url)
    except CredentialsRejected:
        logger.warning("The dental system refused the keys the DSO's sending was set up with", extra=log)
        return True
    except ProviderBusy:
        return None
    except CANNOT_ASK as exc:
        logger.warning("The dental system could not be asked to stop the DSO's sending",
                       extra={**log, "error": type(exc).__name__})
        return False
    logger.info("The dental system stopped the DSO's sending", extra={**log, "stopped": stopped})
    return True


async def _retry(db, dso_id: UUID, *, busy: bool) -> None:
    """Tried again by the sweep in an hour (minutes when the system was only busy)."""
    feed = await feed_of(db, dso_id, lock=True)
    if feed is not None:
        feed.changes_check_at = _now() + (BUSY_RETRY if busy else RETRY_AFTER)
    await db.commit()


# ------------------------------------------------------------------ when it happens

async def clinic_first_load_finished(db, dso_id: UUID, clinic_id: UUID) -> Outcome | None:
    """A clinic's first load is finished: from now on, the webhook gives it its changes. The first
    clinic to finish sets the sending up, starting from that moment; a later one joins the sending
    already there (practice_changes.first_load_finished calls this)."""
    feed = await feed_of(db, dso_id, lock=True)
    clinic = await db.get(RegisteredClinics, clinic_id)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if feed is not None and practice is not None and feed.changes_owed_from is None and feed.changes_connected_at is None:
        # From when its first load read the database (practice_changes.first_load_finished).
        feed.changes_owed_from = practice.changes_owed_from or practice.first_load_done_at
    await db.commit()
    return await connect(db, dso_id) if feed is not None else None


async def clinic_switched_off(db, dso_id: UUID, clinic_id: UUID) -> bool | None:
    """A clinic of the DSO was switched off: the webhook drops its changes from that moment. If
    the sending was set up with its keys, it is moved to another clinic's, or stopped when no
    clinic takes changes any more. None when the sending is not this clinic's; else whether it
    no longer is (the sweep tries again when not)."""
    feed = await feed_of(db, dso_id)
    if feed is None or feed.sender_clinic_id != clinic_id:
        await db.commit()
        return None
    await connect(db, dso_id)
    feed = await feed_of(db, dso_id)
    await db.commit()
    return feed is None or feed.sender_clinic_id != clinic_id


async def sending_after_switch_off(db, clinic: RegisteredClinics) -> str | None:
    """What the DSO's team is told about its one sending when this clinic is switched off (owner,
    2026-12-09): None when the sending does not use the clinic's keys; else whose keys it moves
    to (clinic_switched_off moves it), that it stops, or that no other clinic's keys can take
    over. Asks nothing and changes nothing: read before the switch-off is saved, with it."""
    if clinic.dso_id is None or not await shares(db, clinic.dso_id):
        return None
    feed = await db.scalar(select(DsoPracticeFeed).where(DsoPracticeFeed.dso_id == clinic.dso_id).limit(1))
    if feed is None or feed.sender_clinic_id != clinic.id:
        return None
    others = [other for other in await db.scalars(select(RegisteredClinics).where(
        RegisteredClinics.dso_id == clinic.dso_id, RegisteredClinics.id != clinic.id))]
    system, name = system_name(feed.provider), clinic.clinic_name
    sent_with = f"Your clinics' {system} changes were sent with {name}'s keys."
    after = _pick_sender(feed, others)
    if after is not None:
        return f"{sent_with} FumiSync is moving the sending to {after.clinic_name}'s keys."
    if not any(takes_changes(other, feed.provider) for other in others):
        return f"{sent_with} No other clinic takes them, so FumiSync stops the sending."
    return (f"Your clinics' {system} changes are sent with {name}'s keys, and no other clinic has {system} keys "
            "FumiSync can use, so the sending stays on them. Save keys on another clinic's settings page and "
            "FumiSync moves it.")


async def stop_soon(db, clinic: RegisteredClinics) -> None:
    """The clinic is being switched off: if the DSO's sending uses its keys, the next sweep moves
    it, should the job that moves it at once be lost. Saved with the switch-off; asks nothing."""
    if clinic.dso_id is None:
        return
    feed = await db.scalar(select(DsoPracticeFeed).where(DsoPracticeFeed.dso_id == clinic.dso_id).limit(1))
    if feed is not None and feed.sender_clinic_id == clinic.id:
        feed.changes_check_at = None


async def look_after_shared(db, *, now: datetime, deadline: float) -> dict:
    """The sweep's part for DSOs sharing a database (practice_changes.look_after_changes calls it,
    within its own time): stop a sending no longer wanted (the DSO stopped sharing, its computer
    was removed, or none of its clinics takes changes), and look again at the others that are due."""
    due = or_(DsoPracticeFeed.changes_check_at.is_(None), DsoPracticeFeed.changes_check_at <= now)
    some_clinic_takes = (select(RegisteredClinics.id)
                         .join(ClinicIntegrations, ClinicIntegrations.clinic_id == RegisteredClinics.id)
                         .where(RegisteredClinics.dso_id == DsoPracticeFeed.dso_id,
                                RegisteredClinics.is_disabled.is_not(True), ClinicIntegrations.kind == PRACTICE,
                                ClinicIntegrations.provider == DsoPracticeFeed.provider,
                                ClinicIntegrations.first_load_done_at.is_not(None))
                         .exists())
    asked_for = and_(Dso.shares_practice_database.is_(True), DsoPracticeFeed.computer_name.is_not(None))
    wanted = and_(asked_for, some_clinic_takes)
    feeds = select(DsoPracticeFeed.dso_id).join(Dso, Dso.id == DsoPracticeFeed.dso_id).where(due)
    to_stop = (await db.execute(feeds.add_columns(DsoPracticeFeed.provider, asked_for).where(
        or_(DsoPracticeFeed.changes_connected_at.is_not(None), DsoPracticeFeed.sender_clinic_id.is_not(None)),
        ~wanted).limit(SWEEP_LIMIT))).all()
    to_check = list(await db.scalars(feeds.where(wanted)
                                     .order_by(DsoPracticeFeed.changes_check_at.asc().nulls_first()).limit(SWEEP_LIMIT)))
    await db.commit()
    stopped = checked = 0
    for dso_id, provider, still_asked_for in to_stop:
        if time.monotonic() > deadline:
            break
        # Still shared, with a computer: it stops because no clinic is left, which the DSO's log says.
        stopped += await disconnect(db, dso_id, log=_nobody_left(provider) if still_asked_for else None)
    with bulk_work():  # nobody waits on a daily look: live changes take the system's turns first
        for dso_id in to_check:
            if time.monotonic() > deadline:
                break
            if await connect(db, dso_id) is not None:
                checked += 1
    return {"stopped": stopped, "checked": checked}


# ------------------------------------------------------------------ what the pages show

def clinic_changes_status(clinic: RegisteredClinics, feed: DsoPracticeFeed | None) -> dict:
    """A sharing DSO's clinic's settings page: its DSO's sending, as it concerns this clinic."""
    practice = clinic.connection(PRACTICE)
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    computer = feed.computer_name if feed is not None else None
    if not computer:
        status, message = NO_COMPUTER, (f"Your DSO's clinics share one {system} database. The DSO's owner types the "
                                        f"computer that sends its changes, on the DSO's settings, so changes made in "
                                        f"{system} reach {crm}.")
    elif practice is None or practice.first_load_done_at is None:
        status, message = WAITING_FOR_FIRST_LOAD, (f"{system} starts sending the clinic's changes once its first "
                                                   "load is finished.")
    elif feed.changes_problem:
        status, message = PROBLEM, feed.changes_problem
    elif feed.changes_connected_at is None:
        status, message = CONNECTING, f"FumiSync is telling {system} where to send your DSO's changes."
    else:
        status, message = CONNECTED, (f"{system} sends the appointment changes of your DSO's clinics to FumiSync "
                                      f"from {computer}.")
    return {"computer_name": computer, "status": status, "message": message, "shared": True,
            "connected_at": feed.changes_connected_at if feed is not None else None,
            "last_change_at": practice.last_change_at if practice is not None else None}


def dso_changes_status(feed: DsoPracticeFeed, clinics: list[RegisteredClinics]) -> dict:
    """The DSO's settings page: its one sending."""
    system = system_name(feed.provider)
    sender = next((clinic for clinic in clinics if clinic.id == feed.sender_clinic_id), None)
    if not feed.computer_name:
        status, message = NO_COMPUTER, (f"Type the name of the computer that sends {system}'s changes, so changes "
                                        "made in it reach each clinic's CRM.")
    elif not any(takes_changes(clinic, feed.provider) for clinic in clinics):
        status, message = WAITING_FOR_FIRST_LOAD, (f"{system} starts sending its changes once a clinic's first load "
                                                   "is finished.")
    elif feed.changes_problem:
        status, message = PROBLEM, feed.changes_problem
    elif feed.changes_connected_at is None:
        status, message = CONNECTING, f"FumiSync is telling {system} where to send its changes."
    else:
        status, message = CONNECTED, (f"{system} sends the appointment changes of all the DSO's clinics to FumiSync "
                                      f"from {feed.computer_name}" + (f", with {sender.clinic_name}'s keys." if sender else "."))
    return {"computer_name": feed.computer_name, "status": status, "message": message, "shared": True,
            "connected_at": feed.changes_connected_at, "last_change_at": feed.last_change_at}
