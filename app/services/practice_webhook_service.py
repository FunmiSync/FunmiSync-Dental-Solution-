"""Accept the dental system's webhook: check the sender, keep each change that can matter to the
CRM, and add it to the clinic's line.

It is the same line as the CRM's changes (inbound_events, origin "practice"), so the two
directions are worked through in the order they arrived. Each change is saved with its sync log
in one commit, as a CRM webhook's is; a copy of a change saved in the last few minutes (the
dental system sending it again after a failed delivery) is not saved twice.

Left out before the line, from our own rows only (crm_appointment_service.worth_queueing):
appointments of another clinic sharing the dental system's database, changes the CRM already
shows (including our own changes coming back), and appointments in chairs the clinic does not
sync. None of them could change the CRM, and each would otherwise fill the sync log. An
appointment of this clinic's moved to another clinic of the database is kept: it left this
clinic's schedule, and is saved as gone from it, so its CRM booking is cancelled while the other
clinic books its own (Codex review #4, 2026-12-09; crm_appointment_service.seen_by).

Each row is read on its own. One FumiSync cannot read is held for our team, encrypted, before the
delivery is answered (services.quarantine; owner, 2026-12-16): the rest of the batch goes on, and
the held row is replayed through this same intake once the reader is fixed. Should holding it fail,
the delivery is refused, so the dental system sends it again.

Nothing is taken before the clinic's first load has finished (owner, 2026-12-08): the first load
copies the appointments as they are then, and only changes from that moment on are sent. FumiSync
sets up the sending only after it (practice_changes), so only a stray sender is ignored here.
Each delivery taken notes when it arrived, which the settings page shows.

Nothing is taken from a switched-off clinic, from the moment it is switched off (owner,
2026-12-08). Its deliveries are answered as taken (queued 0), so its dental system drops them:
a refusal would make it try again every few seconds, re-reading up to three days of changes on
the office's server each time, and deliver them all once the clinic is switched on again. The
switch-off also tells the system to stop sending (practice_changes.stop_switched_off).

A DSO whose clinics share one database has one webhook for all of them (shared_practice_changes,
owner 2026-12-08): /webhook/practice/<dental system>/dso/<dso id>. Only the key of the clinic whose
keys set the sending up is taken. Each row goes to the DSO's clinic registered with the clinic
number it names, and is taken as that clinic's own webhook takes it. Another clinic whose logbook
holds the appointment takes it too, as gone from its schedule: it moved between them. A row
naming no clinic (a deletion may not) goes to the clinic that holds that appointment: booked in
its logbook first, then a change of it still waiting in its line (its first sync not made yet),
then cancelled there (Codex review #5, 2026-12-09). A deletion naming no clinic goes to every
clinic that holds it: moved, then deleted before the lines ran, both still hold it (Codex review
#7, 2026-12-11). A row whose clinic does not take changes
(not registered with FumiSync, switched off, or its first load not started) is dropped and
counted as ignored; the batch is still answered as taken. A clinic whose first load is under way
takes them: the DSO's sending may already run for its other clinics (services.first_load). Such a clinic's own webhook
takes nothing either: its DSO's sends for it.
"""
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import NoReturn
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.domain.appointment_status import BROKEN
from app.infrastructure import line_queue
from app.infrastructure.database import reload_expired
from app.integrations.practice.ports import PracticeChange, PracticeEvents
from app.integrations.practice.registry import practice_keys, practice_provider
from app.models.entities import Appointments, AppointmentSyncLog, DsoPracticeFeed, RegisteredClinics
from app.services import first_load, quarantine, shared_practice_changes as shared
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from app.services.clinic_connections import PRACTICE
from app.services.clinic_line import practice_entry
from app.services.crm_appointment_service import belongs_to, open_changes, seen_by, worth_queueing
from app.services.crm_webhook_service import copy_came_lately
from app.services.errors import NotFound, OperationFailed, PermissionDenied

logger = logging.getLogger(__name__)


async def get_practice_webhook_clinic(db, *, clinic_id: UUID, provider: str) -> RegisteredClinics:
    clinic = await db.scalar(select(RegisteredClinics).filter_by(id=clinic_id).limit(1))
    if clinic is None:
        logger.warning("Dental-system webhook for an unknown clinic", extra={"clinic_id": str(clinic_id)})
        raise NotFound("clinic not found wrong webhook url ")
    if practice_provider(clinic) != (provider or "").strip().lower():
        raise PermissionDenied("incorrect webhook url")
    return clinic


def check_practice_sender(clinic: RegisteredClinics, events: PracticeEvents, headers: Mapping[str, str]) -> None:
    """Refuse a request that does not come from the clinic's own dental system."""
    if not events.is_sender(headers=headers, keys=practice_keys(clinic)):
        logger.warning("Dental-system webhook sender check failed", extra={"clinic_id": str(clinic.id)})
        raise PermissionDenied("invalid webhook credentials")


async def accept_practice_changes(db, clinic: RegisteredClinics, *, events: list[dict],
                                  reader: PracticeEvents, replay: quarantine.Replay | None = None) -> dict:
    """replay: a held row going through again (services.quarantine): taken only if the clinic takes
    changes now, dated when it first arrived, and read again from the dental system in the line."""
    if clinic.is_disabled:
        if replay is not None:
            raise quarantine.NotNow("the clinic is switched off")
        logger.info("Dental-system changes ignored: the clinic is switched off",
                    extra={"clinic_id": str(clinic.id), "received": len(events)})
        return {"status": 200, "received": len(events), "queued": 0, "held": 0, "clinic": clinic.id}
    practice = clinic.connection(PRACTICE)
    if practice is None or practice.first_load_done_at is None:
        if replay is not None:
            raise quarantine.NotNow("the clinic's first load is not finished")
        logger.info("Dental-system changes ignored: the clinic's first load is not finished",
                    extra={"clinic_id": str(clinic.id), "received": len(events)})
        return {"status": 200, "received": len(events), "queued": 0, "held": 0, "clinic": clinic.id}
    if replay is None and clinic.dso_id is not None and await shared.shares(db, clinic.dso_id):
        # A sending of its own, left from before its DSO shared its database: the DSO's sends the
        # same changes, and the sweep stops this one. (A held row came while the clinic's own
        # sending was the one: it is taken.)
        logger.info("Dental-system changes ignored: the clinic's DSO sends them",
                    extra={"clinic_id": str(clinic.id), "received": len(events)})
        return {"status": 200, "received": len(events), "queued": 0, "held": 0, "clinic": clinic.id}
    read, unreadable = _read_each(reader, events, replay=replay)
    if unreadable:
        # Held before the delivery is answered; a failure to hold them refuses it (OperationFailed).
        await quarantine.hold_changes(db, rows=unreadable, provider=reader.name, clinic=clinic)
        await quarantine.tell_team(db, quarantine.Whose(clinic.id))
        await reload_expired(db, clinic)
    changes = []
    try:
        # A row naming another clinic of the database is that clinic's, unless the appointment was
        # this clinic's: then it left this clinic's schedule (crm_appointment_service.seen_by).
        linked = await _linked_here(db, clinic, [change.appointment_id for _, change in read
                                                 if not belongs_to(clinic, change)])
        changes = [(event, change) for event, change in read
                   if belongs_to(clinic, change) or change.appointment_id in linked]
    except Exception as exc:
        await _not_taken(db, exc, clinic_id=clinic.id)
    if read and not changes:
        quarantine.handled(replay, "a row of another clinic of the database")
    queued = await _take(db, clinic, changes, replay=replay)
    logger.info("Dental-system changes accepted",
                extra={"clinic_id": str(clinic.id), "received": len(events), "queued": queued,
                       "held": len(unreadable)})
    return {"status": 200, "received": len(events), "queued": queued, "held": len(unreadable), "clinic": clinic.id}


def _read_each(reader: PracticeEvents, events: list[dict], *, replay: quarantine.Replay | None
               ) -> tuple[list[tuple[dict, PracticeChange]], list[tuple[dict, BaseException]]]:
    """Each row read on its own: one FumiSync cannot read is held (services.quarantine), and never
    stops the rest of its batch. A replayed row still unreadable stays held."""
    read, unreadable = [], []
    for event in events:
        try:
            read.append((event, reader.to_change(event)))
        except quarantine.UNREADABLE as exc:
            if replay is not None:
                raise quarantine.StillUnreadable(exc) from exc
            logger.warning("A dental-system row FumiSync cannot read is held for our team",
                           extra={"reason": quarantine.sanitize(exc)})
            unreadable.append((event, exc))
    return read, unreadable


async def _take(db, clinic: RegisteredClinics, changes: list[tuple[dict, PracticeChange]], *,
                replay: quarantine.Replay | None = None) -> int:
    """Add the clinic's changes that can matter to its CRM to its line; how many joined it."""
    logs = AppointmentSyncLogService(db)
    saved: list[AppointmentSyncLog] = []
    try:
        for event, change in changes:
            change = seen_by(clinic, change)  # one that left this clinic is saved as gone from it
            if not await worth_queueing(db, clinic, change):
                quarantine.handled(replay, "nothing in it for the CRM")
                continue
            sync_log = await _accept(db, clinic, event=event, change=change, logs=logs, replay=replay)
            if sync_log is not None:
                saved.append(sync_log)
            else:
                quarantine.handled(replay, "a copy of a change already in the line")
    except Exception as exc:
        await _not_taken(db, exc, clinic_id=clinic.id)
    if replay is None:  # a replay is not a delivery
        await _arrived(db, clinic)
    for sync_log in saved:
        await logs.publish_change(sync_log)
    if saved:
        try:
            await line_queue.queue_clinic(clinic.id, job_id=str(uuid4()))
        except Exception:
            # Safe in Postgres already: the clinic's next job or the recovery sweep picks them up.
            logger.exception("Could not queue a job for the clinic's line", extra={"clinic_id": str(clinic.id)})
    return len(saved)


async def _not_taken(db, exc: Exception, **log) -> NoReturn:
    """What was saved stays saved; the rest comes again, because the dental system resends a
    batch it was not told was taken."""
    await db.rollback()
    logger.exception("Failed to accept the dental system's changes", extra={k: str(v) for k, v in log.items()})
    raise OperationFailed("Unable to accept the dental system's changes") from exc


# ------------------------------------------------------------------ a DSO's shared database

async def get_shared_practice_feed(db, *, dso_id: UUID, provider: str) -> DsoPracticeFeed:
    feed = await shared.feed_of(db, dso_id)
    if feed is None:
        logger.warning("Dental-system webhook for a DSO with no shared database", extra={"dso_id": str(dso_id)})
        raise NotFound("DSO not found wrong webhook url ")
    if feed.provider != (provider or "").strip().lower():
        raise PermissionDenied("incorrect webhook url")
    return feed


async def check_shared_practice_sender(db, feed: DsoPracticeFeed, events: PracticeEvents,
                                       headers: Mapping[str, str]) -> None:
    """Refuse a request that does not come with the key the DSO's sending was set up with: one of
    its clinics' own keys (shared_practice_changes)."""
    sender = await db.get(RegisteredClinics, feed.sender_clinic_id) if feed.sender_clinic_id is not None else None
    if sender is None or sender.dso_id != feed.dso_id or not events.is_sender(headers=headers, keys=practice_keys(sender)):
        logger.warning("Dental-system webhook sender check failed", extra={"dso_id": str(feed.dso_id)})
        raise PermissionDenied("invalid webhook credentials")


async def accept_shared_practice_changes(db, feed: DsoPracticeFeed, *, events: list[dict],
                                         reader: PracticeEvents, replay: quarantine.Replay | None = None) -> dict:
    """Give each row to the DSO's clinic it names, and take it as that clinic's own webhook does. A
    row FumiSync cannot read names no clinic it can trust: it is held as the DSO's."""
    dso_id = feed.dso_id
    if not await shared.shares(db, dso_id):
        if replay is not None:
            raise quarantine.NotNow("the DSO no longer shares its database")
        # The DSO stopped sharing: each clinic's own sending takes over, and the sweep stops this one.
        logger.info("Shared dental-system changes ignored: the DSO no longer shares its database",
                    extra={"dso_id": str(dso_id), "received": len(events)})
        return {"status": 200, "received": len(events), "queued": 0, "ignored": len(events), "held": 0, "dso": dso_id}
    clinics = await shared.dso_clinics(db, dso_id)
    # A clinic whose first load is under way takes them too: the DSO's sending may be running
    # already, for its other clinics, and would not send them again once the load is done.
    loading = await first_load.loading(db, [clinic.id for clinic in clinics])
    taking = [clinic for clinic in clinics if clinic.clinic_number and (
        shared.takes_changes(clinic, feed.provider) or (clinic.id in loading and not clinic.is_disabled))]
    by_number = {clinic.clinic_number: clinic for clinic in taking}
    groups: dict[UUID, tuple[RegisteredClinics, list]] = {}
    ignored, not_taking = 0, False
    read, unreadable = _read_each(reader, events, replay=replay)
    if unreadable:
        await quarantine.hold_changes(db, rows=unreadable, provider=feed.provider, dso_id=dso_id)
        await quarantine.tell_team(db, quarantine.Whose(dso_id=dso_id))
        await reload_expired(db, feed, *taking)
    try:
        holders = await _holders_of(db, taking, [change.appointment_id for _, change in read])
        for event, change in read:
            linked = holders.get(change.appointment_id, [])
            if change.clinic_number is None:
                # A row naming no clinic: the clinic that holds it (_holders_of). A deletion goes to
                # every clinic holding it: moved, then deleted before either line ran, the one it
                # left still shows it booked, while the one it moved to waits to book it (Codex
                # review #7, 2026-12-11). Each cancels its own; one with nothing to cancel drops it.
                targets = linked if change.deleted else linked[:1]
            else:
                # The clinic it names, and any other that links it: there it left the schedule,
                # moved to the named clinic (Codex review #4, 2026-12-09; crm_appointment_service.seen_by).
                named = by_number.get(change.clinic_number)
                targets = ([named] if named else []) + [clinic for clinic in linked if clinic is not named]
            if not targets:
                if change.clinic_number is not None:
                    not_taking = True  # the clinic it names takes no changes now (switched off, or gone)
                else:
                    quarantine.handled(replay, "it names no clinic, and no clinic of the DSO holds the appointment")
                ignored += 1
                continue
            for clinic in targets:
                groups.setdefault(clinic.id, (clinic, []))[1].append((event, change))
    except Exception as exc:
        await _not_taken(db, exc, dso_id=dso_id)
    if replay is not None and not_taking:
        # Kept until that clinic takes changes again, or our team drops it (review, 2026-12-16).
        raise quarantine.NotNow("the clinic it names does not take changes now")
    queued = 0
    for clinic, changes in groups.values():
        queued += await _take(db, clinic, changes, replay=replay)
    if replay is None:
        await _feed_arrived(db, dso_id)
    logger.info("Shared dental-system changes accepted",
                extra={"dso_id": str(dso_id), "received": len(events), "queued": queued, "ignored": ignored,
                       "held": len(unreadable), "clinics": len(groups)})
    return {"status": 200, "received": len(events), "queued": queued, "ignored": ignored, "held": len(unreadable),
            "dso": dso_id}


# How surely a clinic holds an appointment, best first: still booked there, a change to it waiting
# in its line (its first sync not run yet), or cancelled there (it moved away).
_BOOKED, _WAITING, _CANCELLED = 0, 1, 2


async def _holders_of(db, clinics: list[RegisteredClinics],
                      appointment_ids: list[int]) -> dict[int, list[RegisteredClinics]]:
    """For each appointment, the clinics taking changes that hold it: their logbook links it, or a
    change to it still waits in their line, its first sync not run yet (Codex review #5,
    2026-12-09: a deletion right after the booking was dropped, then the booking synced). One, or
    several once it moved between them. The one holding it most surely first."""
    if not clinics or not appointment_ids:
        return {}
    by_id = {clinic.id: clinic for clinic in clinics}
    wanted = set(appointment_ids)
    held: dict[int, dict[UUID, int]] = {}

    def hold(appointment_id: int, clinic_id: UUID, how: int) -> None:
        clinics_holding = held.setdefault(appointment_id, {})
        clinics_holding[clinic_id] = min(how, clinics_holding.get(clinic_id, how))
    rows = (await db.execute(select(Appointments.AptNum, Appointments.clinic_id, Appointments.status).where(
        Appointments.clinic_id.in_(list(by_id)), Appointments.AptNum.in_(wanted)))).all()
    for appointment_id, clinic_id, status in rows:
        hold(appointment_id, clinic_id, _CANCELLED if status == BROKEN else _BOOKED)
    for clinic_id, appointment_id in await open_changes(db, list(by_id), wanted):
        hold(appointment_id, clinic_id, _WAITING)
    return {appointment_id: [by_id[clinic_id] for clinic_id, _ in sorted(clinics_holding.items(), key=lambda c: c[1])]
            for appointment_id, clinics_holding in held.items()}


async def _linked_here(db, clinic: RegisteredClinics, appointment_ids: list[int]) -> set[int]:
    """Which of these appointments the clinic holds: its logbook links it, or a change to it still
    waits in its line."""
    if not appointment_ids:
        return set()
    wanted = set(appointment_ids)
    linked = set((await db.scalars(select(Appointments.AptNum).where(
        Appointments.clinic_id == clinic.id, Appointments.AptNum.in_(wanted)))).all())
    return linked | {appointment_id for _, appointment_id in await open_changes(db, [clinic.id], wanted)}


async def _feed_arrived(db, dso_id: UUID) -> None:
    """When the database's last delivery arrived, for the DSO's settings page."""
    try:
        feed = await shared.feed_of(db, dso_id)
        if feed is not None:
            feed.last_change_at = datetime.now(timezone.utc)
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Could not note the shared database's delivery", extra={"dso_id": str(dso_id)})


async def _arrived(db, clinic: RegisteredClinics) -> None:
    """When the dental system's last delivery arrived, for the settings page: proof that it
    sends. Never refuses a delivery already taken."""
    try:
        clinic.connection(PRACTICE).last_change_at = datetime.now(timezone.utc)
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Could not note the dental system's delivery", extra={"clinic_id": str(clinic.id)})
        await reload_expired(db, clinic)


async def _accept(db, clinic: RegisteredClinics, *, event: dict, change: PracticeChange,
                  logs: AppointmentSyncLogService,
                  replay: quarantine.Replay | None = None) -> AppointmentSyncLog | None:
    """Save the change, its sync log and its place in the line in one commit: all or nothing. None
    when it is a copy of the change saved in the last few minutes. A replayed row's held row notes
    the change in the same commit."""
    for attempt in range(2):
        inbound, sync_input = await practice_entry(
            db, clinic, event=event, change=change, received_at=replay.received_at if replay else None,
            replayed_at=replay.replayed_at if replay else None)
        sync_log = await logs.find_sync_log(sync_input)
        if sync_log is not None and await copy_came_lately(db, clinic, sync_log):
            return None
        if sync_log is None:
            sync_log = logs.build_sync_log(sync_input, change_key=await logs.free_change_key(sync_input))
            db.add(sync_log)
        inbound.sync_log_id = sync_log.id
        db.add(inbound)
        if replay is not None:
            await quarantine.note_event(db, replay, inbound.id)
        try:
            await db.commit()
            quarantine.saved_event(replay, inbound.id)
            return sync_log
        except IntegrityError:
            # The same change saved at this very moment (its unique change key): the second try
            # finds that copy. A rollback expires the clinic; reload it before reading it again.
            await db.rollback()
            await reload_expired(db, clinic)
            if attempt:
                raise
    raise AssertionError("unreachable")
