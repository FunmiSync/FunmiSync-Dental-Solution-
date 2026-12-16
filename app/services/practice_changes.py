"""The dental system's own changes, sent to FumiSync: telling the system where to send them, and
keeping it so (OpenDental -> GoHighLevel).

The CRM is told where to send its webhooks by the clinic, who pastes our URL into its workflow.
A dental system may have no screen for that (OpenDental has none), so FumiSync tells it, with
the clinic's keys (practice registry: practice_feed_for). The clinic only types the computer
that sends the changes, on its settings page (OpenDental: the server running its API Service).

Owner, 2026-12-08:
- Nothing is sent before the clinic's first load (its appointments of the coming weeks, copied to
  the CRM) has finished. Then FumiSync connects, and the dental system sends every change from
  that exact moment on. The webhook ignores anything sent before (practice_webhook_service).

What it sets up starts where the system owes its changes from (changes_owed_from), not from
whenever setting it up finally worked (Codex review, 2026-12-08): the first load's end, then how
far the system's own record says it has delivered (FeedState.delivered_until; OpenDental: each
subscription's DateTimeStart, moved on only by a delivery that worked). Being set up is not
having delivered: a sending that keeps failing still owes everything since its last delivery, so
sending re-made after new keys or after a subscription went missing starts from there. A connect
that fails (the system down, a wrong computer) and works an hour later loses nothing in between
either. It starts an hour early (OWED_OVERLAP): the system's clock may differ from ours, and a
change sent twice is dropped as nothing to do, while one never sent is lost. A deliberate stop
(switch-off) clears it. Switched back on within 30 days (owner, 2026-12-09; clinic_switch_on), the
system sends again every change since the switch-off (changes_resend_from): whatever sending is
there is stopped first, since one that was never stopped kept delivering while the clinic was
off, its changes were turned away, and the system counts them as delivered.
- The computer is typed by the clinic, never "every computer": then each front-desk PC would ask
  the office's database for changes too.

The worker's sweep keeps it so (look_after_changes): a connected clinic is looked at again a day
later, an hour later when its system could not be reached or reports a problem, minutes later
when it was busy. These daily looks are bulk work: live changes take the system's turns first
(app.infrastructure.pacer). A switched-off clinic's sending is stopped at once, by a job the
switch-off queues (stop_switched_off), and by the sweep should that job be lost: its system would
otherwise keep trying to deliver, and re-read up to three days of changes at each try.

No dental system is asked inside a database transaction: each call is made between commits.

A DSO whose clinics share one dental-system database has one sending for all of them, set up by
the DSO (shared_practice_changes): none of its clinics has one of its own, so this module hands
such a clinic's first load, new keys and switch-off over to it, and its sweep leaves them out.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select

from app.config import settings
from app.domain.dental_systems import INSTALLED_SYSTEMS, is_installed
from app.domain.errors import CredentialsRejected, ProviderBusy, RequestRefused
from app.infrastructure.pacer import bulk_work
from app.integrations.crm.registry import crm_name
from app.integrations.practice.registry import practice_feed_for, practice_keys, practice_provider, practice_system_name
from app.models.entities import ClinicIntegrations, Dso, RegisteredClinics
from app.services import practice_cleanups, shared_practice_changes as shared
from app.services.clinic_connections import PRACTICE
# Shared with the DSO's sending (shared_practice_changes); kept importable from here.
from app.services.practice_sending import (  # noqa: F401  (re-exported)
    BUSY_RETRY, CANNOT_ASK as _CANNOT_ASK, CHECK_AGAIN, CONNECTED, CONNECTING, NO_COMPUTER, OWED_OVERLAP, PROBLEM,
    RETRY_AFTER, WAITING_FOR_FIRST_LOAD, Outcome, ask_to_send, from_system_clock, next_look, now as _now,
    on_system_clock, stop_sending,
)

logger = logging.getLogger(__name__)

SWEEP_BUDGET_SECONDS = 60           # the sweep has other work: it starts no clinic after this long
SWEEP_LIMIT = 20                    # clinics looked at per sweep (one every 5 minutes)


def changes_url(clinic: RegisteredClinics) -> str:
    """Where the clinic's dental system sends its changes (controllers/webhooks/webhook_practice)."""
    return f"{settings.backend_base_url}/webhook/practice/{practice_provider(clinic)}/{clinic.id}"


def changes_status(clinic: RegisteredClinics) -> dict:
    """The settings page's view of it, in the clinic's words."""
    if is_installed(practice_provider(clinic)):
        from app.services import practice_polling  # its changes are read, not sent
        return practice_polling.status(clinic)
    practice = clinic.connection(PRACTICE)
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    computer = practice.computer_name if practice is not None else None
    if not computer:
        status, message = NO_COMPUTER, (f"Type the name of the computer that sends {system}'s changes, so changes "
                                        f"made in {system} reach {crm}.")
    elif practice.first_load_done_at is None:
        status, message = WAITING_FOR_FIRST_LOAD, (f"{system} starts sending its changes once the clinic's first "
                                                   "load is finished.")
    elif practice.changes_problem:
        status, message = PROBLEM, practice.changes_problem
    elif practice.changes_connected_at is None or practice.changes_resend_from is not None:
        status, message = CONNECTING, f"FumiSync is telling {system} where to send its changes."
    else:
        status, message = CONNECTED, f"{system} sends its appointment changes to FumiSync from {computer}."
    return {"computer_name": computer, "status": status, "message": message,
            "connected_at": practice.changes_connected_at if practice is not None else None,
            "last_change_at": practice.last_change_at if practice is not None else None}


# ------------------------------------------------------------------ connecting

async def connect(db, clinic_id: UUID) -> Outcome | None:
    """Tell the clinic's dental system to send its changes, if it is time: a computer is typed,
    the first load is finished, the clinic is on, and its DSO does not send them for it. None when
    it is not time. Safe to repeat: what is already right is left as it is."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is not None and is_installed(practice.provider):
        # Nothing to tell such a system: FumiSync reads its changes (practice_polling), from where
        # they are owed, or from the switch-off when switched back on.
        await db.commit()
        from app.services import practice_polling
        return await practice_polling.read_changes(db, clinic_id)
    if (clinic is None or clinic.is_disabled or practice is None or not practice.computer_name
            or practice.first_load_done_at is None or await shares_database(db, clinic)):
        return None
    computer, url, system = practice.computer_name, changes_url(clinic), practice_system_name(clinic)
    keys = practice_keys(clinic)  # what it is set up with: its answer is kept only while they are saved
    try:
        feed = practice_feed_for(clinic)
    except LookupError:
        feed = None
    except CredentialsRejected:
        outcome = Outcome(False, f"The clinic's {system} keys are missing. Save them on this page.")
        await _save(db, clinic_id, computer=computer, keys=keys, outcome=outcome)
        return outcome
    if feed is None:
        outcome = Outcome(False, f"FumiSync cannot tell {system} where to send its changes.")
        await _save(db, clinic_id, computer=computer, keys=keys, outcome=outcome)
        return outcome
    resend_from = practice.changes_resend_from
    start = on_system_clock(clinic, resend_from or practice.changes_owed_from)
    await db.commit()  # end the read transaction: nothing waits on the dental system inside one
    if resend_from is not None:
        not_stopped = await _stop_before_resending(db, feed, url=url, system=system, clinic_id=clinic_id)
        if not_stopped is not None:
            await _save(db, clinic_id, computer=computer, keys=keys, outcome=not_stopped)
            return not_stopped
    outcome = await ask_to_send(db, feed, url=url, computer=computer, system=system, clinic_id=clinic_id, start=start)
    await _save(db, clinic_id, computer=computer, keys=keys, outcome=outcome, resent_from=resend_from)
    return outcome


async def _stop_before_resending(db, feed, *, url: str, system: str, clinic_id: UUID) -> Outcome | None:
    """Switched back on: stop whatever sending is there, so the one made next starts from the
    switch-off. None when it stopped (or nothing was there); else what to keep, and the sending is
    tried again as after any answer like it. Until it stops, nothing new is set up: a sending
    left from before would go on skipping what it sent while the clinic was off."""
    try:
        await stop_sending(db, feed, url=url)
    except CredentialsRejected:
        return Outcome(False, f"{system} refused the clinic's keys. Save them again on this page.")
    except ProviderBusy:
        return Outcome(None, busy=True)
    except RequestRefused as exc:
        logger.warning("The dental system refused to stop sending before sending again",
                       extra={"clinic_id": str(clinic_id), "reason": str(exc)})
        return Outcome(False, f"{system} refused to send its changes to FumiSync. Check that FumiSync's key is "
                              f"enabled in {system}.")
    except _CANNOT_ASK as exc:
        logger.warning("The dental system could not be asked to stop before sending again",
                       extra={"clinic_id": str(clinic_id), "error": type(exc).__name__})
        return Outcome(None)
    return None


async def shares_database(db, clinic: RegisteredClinics) -> bool:
    """The clinic's DSO sends its dental system's changes for it (shared_practice_changes)."""
    if clinic.dso_id is None:
        return False
    return bool(await db.scalar(select(Dso.shares_practice_database).where(Dso.id == clinic.dso_id)))


async def _save(db, clinic_id: UUID, *, computer: str, keys: dict, outcome: Outcome,
                resent_from: datetime | None = None) -> None:
    """Keep what the system answered. Read again, locked: if the computer or the keys were changed
    while the system was asked, this answer is about what was, not what is (Codex review,
    2026-12-09). Kept, it would mark the new keys connected for a day while nothing sends with
    them. It is dropped and the sending left due at the next sweep (whoever changed it also
    connects at once, or is told the system is busy and waits for that sweep), and what the old
    keys may have set up is owed a stop with them (practice_cleanups)."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True, with_for_update=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is None:
        await db.commit()
        return
    if practice.computer_name != computer or practice_keys(clinic) != keys:
        if practice_keys(clinic) != keys and keys.get("customer_key"):
            await practice_cleanups.remember(db, clinic_id, url=changes_url(clinic), keys=keys)
        practice.changes_check_at = None
        await db.commit()
        return
    now = _now()
    if outcome.connected is not None:
        practice.changes_problem = outcome.problem
        practice.changes_connected_at = (practice.changes_connected_at or now) if outcome.connected else None
        if outcome.connected and outcome.delivered_until is not None:
            # The system's own record of what it delivered, never "it is set up": anything set up
            # later starts here. Taken as it says, even when earlier than what was kept: it is on
            # the system's own clock, which is the one a new start is read on.
            practice.changes_owed_from = from_system_clock(clinic, outcome.delivered_until)
        elif outcome.connected and resent_from is not None:
            practice.changes_owed_from = resent_from  # made again from there: owed from there
        if outcome.connected and resent_from is not None and practice.changes_resend_from == resent_from:
            practice.changes_resend_from = None  # done; one switched off and on again meanwhile is not
    practice.changes_check_at = next_look(outcome, now)
    await db.commit()


async def disconnect(db, clinic_id: UUID, *, allow_switched_off: bool = False) -> bool:
    """Stop the clinic's dental system sending its changes, with its saved keys (what old keys set
    up is practice_cleanups'). True when it stopped, or had nothing to stop."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    if clinic is None:
        return False
    try:
        feed = practice_feed_for(clinic, allow_switched_off=allow_switched_off)
    except (LookupError, CredentialsRejected):
        feed = None
    if feed is None:
        await _stop_failed(db, clinic_id)
        return False
    url = changes_url(clinic)
    await db.commit()
    try:
        stopped = await stop_sending(db, feed, url=url)
    except _CANNOT_ASK as exc:
        logger.warning("The dental system could not be asked to stop sending its changes",
                       extra={"clinic_id": str(clinic_id), "error": type(exc).__name__})
        await _stop_failed(db, clinic_id, busy=isinstance(exc, ProviderBusy))
        return False
    logger.info("The dental system stopped sending its changes", extra={"clinic_id": str(clinic_id), "stopped": stopped})
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True, with_for_update=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is not None:
        practice.changes_connected_at = practice.changes_problem = practice.changes_check_at = None
        practice.changes_owed_from = None  # stopped on purpose: switched on again, it starts then
    await db.commit()
    return True


async def _stop_failed(db, clinic_id: UUID, *, busy: bool = False) -> None:
    """Tried again by the sweep in an hour (minutes when the system was only busy), not at every
    sweep."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True, with_for_update=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is not None:
        practice.changes_check_at = _now() + (BUSY_RETRY if busy else RETRY_AFTER)
    await db.commit()


# ------------------------------------------------------------------ when it happens

async def stop_soon(db, clinic: RegisteredClinics) -> None:
    """The clinic is being switched off, in the caller's transaction; asks nothing itself. A
    sending marked connected: should the job that stops it at once be lost (stop_switched_off),
    the next sweep stops it, rather than its daily look. One that may have been set up without
    being confirmed (owe_stop_if_unconfirmed) is owed a stop, saved with the switch-off: nothing
    else would stop it (Codex review, 2026-12-09)."""
    practice = clinic.connection(PRACTICE)
    if practice is not None and practice.changes_connected_at is not None:
        practice.changes_check_at = None
    await owe_stop_if_unconfirmed(db, clinic)


def _maybe_set_up(practice: ClinicIntegrations | None, keys: dict) -> bool:
    """A sending of the clinic's own may exist that is not marked connected: OpenDental made it,
    but its answer was lost (a timeout). Only once its first load has finished: before that,
    nothing was ever set up."""
    return (practice is not None and practice.changes_connected_at is None and practice.first_load_done_at is not None
            and bool(keys.get("customer_key")))


async def owe_stop_if_unconfirmed(db, clinic: RegisteredClinics) -> bool:
    """The clinic's own sending must stop (the clinic is switched off, or its DSO's sending takes
    over), in the caller's transaction. One marked connected is stopped by disconnect; one that may
    have been set up unconfirmed (_maybe_set_up, with a computer typed: none is set up without) is
    owed a stop with the clinic's keys (practice_cleanups). Whether one is owed now."""
    practice = clinic.connection(PRACTICE)
    keys = practice_keys(clinic)
    if not (_maybe_set_up(practice, keys) and practice.computer_name):
        return False
    await practice_cleanups.remember(db, clinic.id, url=changes_url(clinic), keys=keys)
    return True


async def stop_switched_off(db, clinic_id: UUID) -> bool | None:
    """Stop the clinic's dental system sending its changes now, if the clinic is switched off or
    its computer was removed: the job a switch-off queues. None when there is nothing to stop (it
    was switched on again meanwhile, or was never sending); else whether it stopped.

    A clinic whose DSO sends the changes of all its clinics has no sending of its own (one left
    from before the DSO shared is stopped too); if the DSO's sending uses this clinic's keys, it
    is moved to another clinic's (shared_practice_changes.clinic_switched_off)."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is not None and is_installed(practice.provider):
        await db.commit()
        return None  # nothing sends: FumiSync stops reading a switched-off clinic (practice_polling)
    shared_dso = clinic.dso_id if clinic is not None and await shares_database(db, clinic) else None
    own = None
    if practice is not None and practice.changes_connected_at is not None and (
            clinic.is_disabled or not practice.computer_name or shared_dso is not None):
        own = await disconnect(db, clinic_id, allow_switched_off=True)
    else:
        await db.commit()
    moved = await shared.clinic_switched_off(db, shared_dso, clinic_id) if shared_dso is not None else None
    # What may have been set up unconfirmed (stop_soon owed it a stop with the switch-off).
    owed = await practice_cleanups.run_for_clinic(db, clinic_id) if await practice_cleanups.owes(db, clinic_id) else None
    done = [result for result in (own, moved, owed) if result is not None]
    return all(done) if done else None


async def first_load_finished(db, clinic_id: UUID, *, owed_from: datetime | None = None) -> Outcome | None:
    """The clinic's first load is finished: from now on, its dental system sends every change
    (owner, 2026-12-08). The first load calls this once it is done (services.first_load), with
    owed_from: when it read the system's appointments. A change made while they were being copied
    is owed too, so the sending starts from then. Safe to repeat."""
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True, with_for_update=True)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is None:
        await db.commit()
        return None
    shared_dso = clinic.dso_id if await shares_database(db, clinic) else None
    if practice.first_load_done_at is None:
        practice.first_load_done_at = _now()
        practice.changes_owed_from = owed_from or practice.first_load_done_at
        if practice.changes_connected_at is not None and shared_dso is None:
            # Started again after it was switched off (clinic_switch_on), and its sending from
            # before was never stopped: it went on delivering while the clinic was off, and those
            # changes were turned away. Made again from the load (connect).
            practice.changes_resend_from = practice.changes_owed_from
    await db.commit()
    if shared_dso is not None:  # its DSO's sending takes its changes from now on
        return await shared.clinic_first_load_finished(db, shared_dso, clinic_id)
    return await connect(db, clinic_id)


async def computer_removed(db, clinic: RegisteredClinics) -> None:
    """The clinic's computer is being removed, in the caller's transaction. A sending marked
    connected is stopped by disconnect (after_computer_removed). One set up but never confirmed
    (OpenDental made it, but its answer was lost: a timeout) is not marked connected, so nothing
    else would stop it, and it would keep sending: it is owed a stop with the clinic's keys
    (practice_cleanups), in that same commit. Only once the first load has finished: before
    that, nothing was ever set up."""
    keys = practice_keys(clinic)
    if _maybe_set_up(clinic.connection(PRACTICE), keys):
        await practice_cleanups.remember(db, clinic.id, url=changes_url(clinic), keys=keys)


async def after_computer_removed(db, clinic_id: UUID, *, was_connected: bool) -> bool:
    """The clinic's computer was removed (computer_removed, with it): stop what it sent. True when
    stopped, or nothing was sent; otherwise the sweep stops it within the hour."""
    if was_connected:
        return await disconnect(db, clinic_id)
    return await practice_cleanups.run_for_clinic(db, clinic_id)


async def keys_replaced(db, clinic: RegisteredClinics, *, old_keys: dict) -> None:
    """New keys are being saved for the clinic, in the caller's transaction. What its old keys set
    up keeps delivering with the old key, which the webhook then refuses, until it is stopped with
    those keys: they are kept to do so (practice_cleanups), in that same commit, so a dental system
    down right now, or a server stopping after the save, still leaves the stop owed. For its own
    sending, if one may exist or be being set up (a computer is typed, or one is still set up);
    for its DSO's, if that sending uses its keys. Either is also due at the next sweep, connected or
    not (keys the system refused left it unconnected): should after_new_keys not run, the sweep
    sets it up with the new keys."""
    if old_keys == practice_keys(clinic):
        return
    stoppable = bool(old_keys.get("customer_key"))  # missing or unreadable keys set nothing up
    practice = clinic.connection(PRACTICE)
    if practice is not None and (practice.computer_name or practice.changes_connected_at is not None):
        if stoppable:
            await practice_cleanups.remember(db, clinic.id, url=changes_url(clinic), keys=old_keys)
        practice.changes_check_at = None
    if clinic.dso_id is not None:
        feed = await shared.feed_of(db, clinic.dso_id, lock=True)
        if feed is not None:
            if stoppable and feed.sender_clinic_id == clinic.id:
                await practice_cleanups.remember(db, clinic.id, url=shared.shared_changes_url(clinic.dso_id, feed.provider),
                                                 keys=old_keys)
            feed.changes_check_at = None  # new keys may be what its sending lacked


async def after_new_keys(db, clinic_id: UUID) -> None:
    """New keys for the clinic's dental system were saved (keys_replaced, with them): stop what the
    old keys set up, then set the sending up with the new ones, if it is time (connect checks: a
    computer, the first load finished, switched on). Connected or not before: keys the system
    refused left it unconnected, and good keys must not wait for the sweep (Codex review,
    2026-12-09). New keys may also be what its DSO's sending lacked. The sending is set up even
    when the old one cannot be stopped yet: the webhook refuses the old key's deliveries, so
    nothing is taken twice, and the sweep stops it."""
    await practice_cleanups.run_for_clinic(db, clinic_id)
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True)
    if clinic is not None and await shares_database(db, clinic):
        await shared.connect(db, clinic.dso_id)
        return
    await db.commit()
    if clinic is not None:
        await connect(db, clinic_id)


async def look_after_changes(db, *, now: datetime | None = None) -> dict:
    """The sweep's part: stop what switched-off clinics (or clinics whose computer was removed, or
    whose DSO now sends for them) still send, and look again at connected clinics that are due.
    Each clinic waits its turn (changes_check_at), so a system that cannot be reached is asked
    once an hour, not at every sweep. Then the same for DSOs sharing one database
    (shared_practice_changes.look_after_shared), within the same time."""
    now = now or _now()
    deadline = time.monotonic() + SWEEP_BUDGET_SECONDS
    due = or_(ClinicIntegrations.changes_check_at.is_(None), ClinicIntegrations.changes_check_at <= now)
    # Not the systems FumiSync reads rather than tells (practice_polling): nothing of theirs sends.
    practice_rows = (select(ClinicIntegrations.clinic_id)
                     .join(RegisteredClinics, RegisteredClinics.id == ClinicIntegrations.clinic_id)
                     .outerjoin(Dso, Dso.id == RegisteredClinics.dso_id)
                     .where(ClinicIntegrations.kind == PRACTICE, ClinicIntegrations.provider.not_in(INSTALLED_SYSTEMS),
                            due))
    dso_sends = Dso.shares_practice_database.is_(True)
    to_stop = list(await db.scalars(practice_rows.where(
        ClinicIntegrations.changes_connected_at.is_not(None),
        or_(RegisteredClinics.is_disabled.is_(True), ClinicIntegrations.computer_name.is_(None), dso_sends))
        .limit(SWEEP_LIMIT)))
    to_check = list(await db.scalars(practice_rows.where(
        RegisteredClinics.is_disabled.is_not(True), ClinicIntegrations.computer_name.is_not(None),
        ClinicIntegrations.first_load_done_at.is_not(None), or_(Dso.id.is_(None), ~dso_sends))
        .order_by(ClinicIntegrations.changes_check_at.asc().nulls_first()).limit(SWEEP_LIMIT)))
    await db.commit()
    stopped = checked = 0
    for clinic_id in to_stop:
        if time.monotonic() > deadline:
            break
        stopped += await disconnect(db, clinic_id, allow_switched_off=True)
    stopped += await practice_cleanups.run_due(db, now=now, deadline=deadline)  # what old keys set up
    with bulk_work():  # nobody waits on a daily look: live changes take the system's turns first
        for clinic_id in to_check:
            if time.monotonic() > deadline:
                break
            if await connect(db, clinic_id) is not None:
                checked += 1
    dsos = await shared.look_after_shared(db, now=now, deadline=deadline)
    return {"stopped": stopped + dsos["stopped"], "checked": checked + dsos["checked"]}
