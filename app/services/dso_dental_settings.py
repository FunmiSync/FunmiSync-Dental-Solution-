"""A DSO's dental system, on the DSO's settings (owner, 2026-12-08): do its clinics share one
dental-system database, which system it is, and the computer that sends its changes.

The DSO's whole team sees it; only the DSO's owner changes it, since it decides how every
clinic's changes reach FumiSync. Each change goes in the DSO's audit log (category settings).

Switching to one shared database: every switched-on clinic of the DSO must be on that system and
have its number in it, since each change the database sends names its clinic by that number.
Each clinic's own sending is stopped, and the DSO's one sending (shared_practice_changes) is set
up, starting from the earliest moment any clinic was still owed changes from, so nothing made
during the switch is missed. Switching back: each clinic is owed its changes from where the
shared sending had got to, the shared sending is stopped, and each clinic's own is set up by the
sweep once its computer is typed on its settings. Either way, a change may come twice while it
switches: the second is dropped as nothing to do.

No dental system is asked inside a database transaction: the change is saved first.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from app.integrations.practice.registry import practice_provider, sends_changes, system_name
from app.models.entities import Dso, DsoPracticeFeed, RegisteredClinics, Users
from app.schemas.api import dso_dental_system_in
from app.services import practice_changes, practice_cleanups, shared_practice_changes as shared
from app.services.audit_logs import person, record_event
from app.services.clinic_connections import PRACTICE
from app.services.errors import InvalidRequest, NotFound, PermissionDenied
from app.services.practice_sending import Outcome


async def dental_system_page(db, *, dso_id: UUID, user_id: UUID) -> dict:
    dso = await db.scalar(select(Dso).where(Dso.id == dso_id).limit(1))
    if dso is None:
        raise NotFound("Dso Not Found")
    page = {"dso_id": dso.id, "shares_practice_database": dso.shares_practice_database,
            "can_edit": dso.user_id == user_id, "emr_type": None, "name": None, "changes": None}
    feed = await shared.feed_of(db, dso_id) if dso.shares_practice_database else None
    if feed is not None:
        page.update(emr_type=feed.provider, name=system_name(feed.provider),
                    changes=shared.dso_changes_status(feed, await shared.dso_clinics(db, dso_id)))
    return page


async def change_dental_system(db, *, dso_id: UUID, payload: dso_dental_system_in, by: Users) -> dict:
    # Locked until saved: a clinic registered meanwhile waits, then is checked against this
    # (registration._fits_shared_database).
    dso = await db.scalar(select(Dso).where(Dso.id == dso_id).with_for_update()
                          .execution_options(populate_existing=True))
    if dso is None:
        raise NotFound("Dso Not Found")
    if dso.user_id != by.id:
        raise PermissionDenied("Only the DSO's owner can change how its clinics' dental system sends its changes.")
    feed = await shared.feed_of(db, dso_id, lock=True)
    clinics = await shared.dso_clinics(db, dso_id)
    if payload.shares_practice_database:
        return await _share(db, dso, feed, clinics, payload=payload, by=by)
    return await _separate(db, dso, feed, clinics, by=by)


async def _share(db, dso: Dso, feed: DsoPracticeFeed | None, clinics: list[RegisteredClinics], *,
                 payload: dso_dental_system_in, by: Users) -> dict:
    switched_on = [clinic for clinic in clinics if not clinic.is_disabled]
    provider = payload.emr_type or (feed.provider if feed is not None else None) or _the_one_system(switched_on)
    if not provider:
        raise InvalidRequest("Choose the dental system the DSO's clinics share (emr_type).")
    if not sends_changes(provider):
        raise InvalidRequest(f"FumiSync cannot be sent the changes of {provider!r} yet.")
    system = system_name(provider)
    elsewhere = [clinic.clinic_name for clinic in switched_on if practice_provider(clinic) != provider]
    if elsewhere:
        raise InvalidRequest(f"Every clinic sharing one {system} database must be registered with {system}, and "
                             f"these are not: {', '.join(elsewhere)}.")
    unnumbered = [clinic.clinic_name for clinic in switched_on if not clinic.clinic_number or clinic.clinic_number < 1]
    if unnumbered:
        raise InvalidRequest(f"Each change {system} sends names its clinic by its number in {system}, and these "
                             f"clinics were registered without one: {', '.join(unnumbered)}.")
    if feed is not None and feed.provider != provider and feed.sender_clinic_id is not None:
        raise InvalidRequest(f"The DSO's clinics share one {system_name(feed.provider)} database, which still sends "
                             "its changes: stop sharing first, then choose another dental system.")
    if feed is None:
        feed = DsoPracticeFeed(dso_id=dso.id, provider=provider)
        db.add(feed)
    was_shared, old_computer = dso.shares_practice_database, feed.computer_name
    feed.provider, feed.computer_name, feed.changes_check_at = provider, payload.computer_name, None
    own_sendings, owed_stops = [], []
    if not was_shared:
        dso.shares_practice_database = True
        owed = [clinic.connection(PRACTICE).changes_owed_from for clinic in switched_on
                if shared.takes_changes(clinic, provider) and clinic.connection(PRACTICE).changes_owed_from]
        feed.changes_owed_from = min(owed, default=None)
        own_sendings = [clinic.id for clinic in clinics if clinic.connection(PRACTICE) is not None
                        and clinic.connection(PRACTICE).changes_connected_at is not None]
        # One set up but never confirmed is not marked connected: owed a stop, with this commit.
        owed_stops = [clinic.id for clinic in clinics if await practice_changes.owe_stop_if_unconfirmed(db, clinic)]
        _log(db, dso, by, "practice_database_shared", f"Set the DSO's clinics to share one {system} database"
             + (f", whose changes {payload.computer_name} sends" if payload.computer_name else ""),
             payload.computer_name)
    elif payload.computer_name != old_computer:
        if payload.computer_name is None:
            summary = f"Removed the computer that sends {system}'s changes ({old_computer})"
        elif old_computer is None:
            summary = f"Set the computer that sends {system}'s changes to {payload.computer_name}"
        else:
            summary = f"Changed the computer that sends {system}'s changes from {old_computer} to {payload.computer_name}"
        _log(db, dso, by, "practice_computer_changed", summary, payload.computer_name or old_computer)
    await db.commit()

    for clinic_id in own_sendings:  # the DSO's sending takes over; one that fails to stop, the sweep stops
        await practice_changes.disconnect(db, clinic_id, allow_switched_off=True)
    for clinic_id in owed_stops:
        await practice_cleanups.run_for_clinic(db, clinic_id)
    outcome = await shared.connect(db, dso.id)
    return {"shares_practice_database": True, "connected": bool(outcome and outcome.connected),
            "message": _said(outcome, system=system, computer=payload.computer_name)}


async def _separate(db, dso: Dso, feed: DsoPracticeFeed | None, clinics: list[RegisteredClinics], *,
                    by: Users) -> dict:
    if not dso.shares_practice_database:
        return {"shares_practice_database": False, "connected": False,
                "message": "Nothing changed: each clinic types the computer that sends its changes, on its settings."}
    system = system_name(feed.provider) if feed is not None else "the dental system"
    dso.shares_practice_database = False
    for clinic in clinics:
        practice = clinic.connection(PRACTICE)
        if practice is not None and practice.first_load_done_at is not None:
            if feed is not None and feed.changes_owed_from is not None:
                practice.changes_owed_from = feed.changes_owed_from  # what the shared sending had not yet sent
            practice.changes_check_at = None  # the sweep sets up its own sending, once its computer is typed
    _log(db, dso, by, "practice_database_separate",
         f"Set the DSO's clinics to each have their own {system} database", None)
    await db.commit()
    stopped = await shared.disconnect(db, dso.id) if feed is not None else True
    message = (f"Saved. Each clinic now types the computer that sends its {system} changes, on its settings page; "
               "FumiSync sets up each clinic's sending within minutes once it is typed.")
    if not stopped:
        message += f" {system} could not be reached to stop the DSO's sending: FumiSync stops it within the hour."
    return {"shares_practice_database": False, "connected": False, "message": message}


def _the_one_system(clinics: list[RegisteredClinics]) -> str | None:
    """The dental system every clinic is on; None when there is none, or more than one."""
    systems = {practice_provider(clinic) for clinic in clinics}
    return systems.pop() if len(systems) == 1 else None


def _log(db, dso: Dso, by: Users, action: str, summary: str, target: str | None) -> None:
    record_event(db, by=person(by), action=action, category="settings", summary=summary, target=target,
                 dso_id=dso.id, entity_type="dso", entity_id=dso.id)


def _said(outcome: Outcome | None, *, system: str, computer: str | None) -> str:
    """What the answer tells the owner, after the dental system was asked (or not)."""
    if not computer:
        return (f"Saved. Type the computer that sends {system}'s changes, so changes made in {system} reach each "
                "clinic's CRM.")
    if outcome is None:
        return f"Saved. {system} starts sending its appointment changes to FumiSync once a clinic's first load is finished."
    if outcome.connected is None and outcome.busy:
        return f"Saved, but {system} is busy right now. FumiSync tries again within minutes."
    if outcome.connected is None:
        return f"Saved, but {system} could not be reached. FumiSync tries again within the hour."
    if not outcome.connected:
        return f"Saved, but {outcome.problem}"
    if outcome.problem:
        return f"Saved. {outcome.problem}"
    return (f"Saved. {system} now sends the appointment changes of all the DSO's clinics to FumiSync from {computer}. "
            "Each clinic takes its own once its first load is finished.")
