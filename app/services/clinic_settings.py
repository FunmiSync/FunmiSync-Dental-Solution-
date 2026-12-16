"""A clinic's settings page: its keys, its chair map, its webhook secret, its name and timezone,
and the computer that sends its dental system's changes.

The clinic's whole team sees the page; its admins and managers change it (the controller
checks: rbac.require_clinic_manage). No DSO role opens it: the DSO runs the business, the
clinic's team runs the clinic. A switched-off clinic's settings cannot be changed.

Keys are checked with the provider before they are saved. If the provider refuses them,
nothing is saved. If it cannot answer (down, slow), they are saved anyway and the answer
says they were not checked: a wrong key then only holds the clinic's changes, as it would
have before. Saved keys never leave the server again: the page shows who changed them and
when, nothing of the key.

New keys start again a first load that was waiting for them (services.first_load): it tests them,
then copies the clinic's coming appointments. Saved in the same commit as the keys.

New keys for the clinic's dental system restart a line that was waiting for them, in the same commit
(clinic_line.restart_after_new_keys). If the dental system sends its changes to FumiSync, what the
old keys set up is stopped and set up again with the new ones: the old keys are kept for that in
the same commit too (practice_changes.keys_replaced), so a dental system down at that moment
still has it stopped later, by the worker's sweep.

The timezone can only be changed to the clock the CRM location keeps (as at registration):
otherwise every appointment would be booked hours off. A new CRM location is saved even when
its clock differs, so a clinic moving to a location on another clock can change both; the
answer warns, and the line holds the clinic's changes until the two agree.

A clinic whose DSO shares one dental-system database has no computer of its own: the page shows
the DSO's sending (shared_practice_changes), and the computer is changed on the DSO's settings.

Every change, and every key a provider refused, goes in the clinic's audit log (category
settings) as who changed what. Never a key or a secret; plain settings show old and new.

No provider is called inside a database transaction: the read transaction ends first.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

# NotFound here is the provider's answer "no such record" (not services.errors.NotFound).
from app.domain.errors import CredentialsRejected, IntegrationError, NotFound as NotFoundError, RequestRefused
from app.infrastructure.cache.dashboard_cache import invalidate_dashboards
from app.infrastructure.cache.dso_clinic_page_cache import invalidate_dso_clinic_list_cache
from app.infrastructure.cache.sync_log_cache import invalidate_hot_sync_log_cache
from app.infrastructure.cache.toroforge_billing_cache import invalidate_billing_scope
from app.infrastructure import line_queue
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.crm.registry import crm_adapter_for, crm_name
from app.domain.dental_systems import is_installed
from app.integrations.practice.registry import practice_keys, practice_provider, practice_system_for, practice_system_name
from app.models.entities import ClinicIntegrations, RegisteredClinics, Users
from app.security.encryption import encrypt_secret
from app.security.webhook_secret import WEBHOOK_SECRET_HEADER
from app.services import crm_clock, first_load, practice_changes, shared_practice_changes, sync_alerts
from app.services.audit_logs import person, record_event
from app.services.clinic_connections import (
    CRM, PRACTICE, connection_for, credential, encrypted, is_complete, new_webhook_secret,
)
from app.services.clinic_health import KEYS_REJECTED
from app.services.clinic_line import restart_after_new_keys
from app.services.clinic_time import format_local, is_timezone, same_clock
from app.services.crm_webhook_service import WEBHOOK_SECRET_CHANGED, webhook_url
from app.services.errors import Conflict, InvalidRequest, NotFound, PermissionDenied

logger = logging.getLogger(__name__)

CANNOT_ASK = (IntegrationError, CircuitBreakerOpenError)  # whatever stops a provider from answering


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ the page

async def _changes_status(db, clinic: RegisteredClinics) -> dict:
    """The clinic's own sending, or its DSO's when the DSO shares one database."""
    if not await practice_changes.shares_database(db, clinic):
        return practice_changes.changes_status(clinic)
    return shared_practice_changes.clinic_changes_status(clinic, await shared_practice_changes.feed_of(db, clinic.dso_id))


async def settings_page(db, clinic: RegisteredClinics, *, can_edit: bool) -> dict:
    practice, crm = clinic.connection(PRACTICE), clinic.connection(CRM)
    adapter = crm_adapter_for(clinic.crm_type)
    return {
        "clinic_id": clinic.id,
        "clinic_name": clinic.clinic_name,
        "clinic_timezone": clinic.clinic_timezone,
        "can_edit": can_edit,
        "dental_system": {
            "provider": practice_provider(clinic),
            "name": practice_system_name(clinic),
            "keys_saved": is_complete(practice),
            "keys_changed_at": practice.keys_changed_at if practice else None,
            "keys_changed_by": await _who(db, practice.keys_changed_by if practice else None),
            "changes": await _changes_status(db, clinic),
        },
        "crm": {
            "provider": crm.provider if crm else (clinic.crm_type or "").lower(),
            "name": adapter.display_name if adapter else clinic.crm_type,
            "location_id": crm.account_ref if crm else None,
            "calendar_id": credential(crm, "calendar_id"),
            "keys_saved": is_complete(crm),
            "keys_changed_at": crm.keys_changed_at if crm else None,
            "keys_changed_by": await _who(db, crm.keys_changed_by if crm else None),
            "webhook_url": webhook_url(clinic),
            "webhook_secret_changed_at": crm.secret_changed_at if crm else None,
            "webhook_secret_changed_by": await _who(db, crm.secret_changed_by if crm else None),
        },
        "chair_map": clinic.operatory_calendar_map or {},
        "first_load": await first_load.status(db, clinic),
        "install": await _install(db, clinic),
    }


async def _install(db, clinic: RegisteredClinics) -> dict | None:
    """A dental system installed on the clinic's server: how far its setup has come."""
    if not is_installed(practice_provider(clinic)):
        return None
    from app.services import installed_settings  # it uses this module's checks

    try:
        return await installed_settings.view(db, clinic)
    except NotFound:  # registered before its install row could be saved: nothing to show
        return None


def _not_installed(clinic: RegisteredClinics, what: str) -> None:
    """Keys, a computer and the plain chair map are for a system the clinic connects itself."""
    if is_installed(practice_provider(clinic)):
        system = practice_system_name(clinic)
        raise InvalidRequest(f"{system} is connected through the sync program on the clinic's server, with no {what}. "
                             f"The {system} part of this page shows each step.")


async def _who(db, user_id: UUID | None) -> dict | None:
    """Who changed it, by name and email. None when not known (keys saved before this page
    existed) or when that person's account is gone."""
    if user_id is None:
        return None
    user = await db.get(Users, user_id)
    return {"name": user.full_name, "email": user.email} if user is not None else None


# ------------------------------------------------------------------ keys

async def change_dental_keys(db, clinic: RegisteredClinics, *, developer_key: str, customer_key: str,
                             by: Users) -> dict:
    """Check the keys with the dental system, then save them. A line waiting for new keys
    starts again."""
    _must_be_on(clinic)
    _not_installed(clinic, "keys to enter")
    who, system = person(by), practice_system_name(clinic)
    keys = {"developer_key": developer_key, "customer_key": customer_key}
    await db.commit()  # end the read transaction: nothing waits on the dental system inside one
    try:
        await practice_system_for(clinic, keys=keys).check_keys()
        checked = True
    except CredentialsRejected:
        await _refused(db, clinic, who, "practice_keys_changed", f"Tried to change the {system} keys: {system} refused them")
        raise InvalidRequest(f"{system} refused these keys. Check the developer key and the customer key, then save again.")
    except CANNOT_ASK as exc:
        _unchecked(clinic, system, exc)
        checked = False

    # Read again: the line may have rejected the old keys while the new ones were being checked,
    # and the DSO may have switched the clinic off.
    clinic = await _still_on(db, clinic)
    old_keys = practice_keys(clinic)  # read locked: keys another manager saved meanwhile are the old ones
    connection = connection_for(clinic, PRACTICE)
    connection.credentials = encrypted(keys)
    _keys_changed(connection, by)
    await practice_changes.keys_replaced(db, clinic, old_keys=old_keys)  # in the same commit as the keys
    start_again = await first_load.keys_saved(db, clinic)  # a first load waiting for keys: tested again
    record_event(db, by=who, action="practice_keys_changed", category="settings",
                 summary=f"Changed the {system} keys" + ("" if checked else f" ({system} could not check them)"),
                 clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    waiting = clinic.od_health_status == KEYS_REJECTED
    if waiting:
        # Unchecked keys restart it too: the line's next event is the check, and wrong keys
        # only start its key checks again. Not restarting would leave it waiting for good.
        # In the same commit as the keys: saved apart, a stop between them left the keys saved
        # and the line waiting for good (the recovery sweep skips a line waiting for keys).
        restart_after_new_keys(db, clinic, by=who)
    await db.commit()
    if waiting:
        await line_queue.wake_clinic(clinic.id)
    if start_again:
        await line_queue.ring_first_load(clinic.id)
    await _pages_changed(clinic)
    try:
        await practice_changes.after_new_keys(db, clinic.id)
    except Exception:  # saved with the keys: the stop owed, and the sending due at the next sweep
        await db.rollback()
        logger.exception("Could not move the dental system's changes to the new keys", extra={"clinic_id": str(clinic.id)})
    message = (f"{system} accepted the keys." if checked else
               f"Saved, but {system} could not be asked to check the keys. If they are wrong, the clinic's "
               "changes are held and an alert says so.")
    return {"checked": checked, "message": message, "sync_restarted": waiting}


async def change_crm_connection(db, clinic: RegisteredClinics, *, api_key: str, location_id: str, calendar_id: str,
                                by: Users) -> dict:
    """Check the key, the location and the calendar with the CRM, then save them together (a
    calendar belongs to one location). Its webhook secret stays.

    Refused when the CRM clearly says no: the key is refused for the location, there is no such
    location or calendar, or the calendar is another location's. Anything less clear (the CRM
    is down, or answers about the calendar in a way we do not know) saves them unchecked."""
    _must_be_on(clinic)
    adapter = crm_adapter_for(clinic.crm_type)
    if adapter is None:
        raise InvalidRequest("This clinic's CRM is not supported")
    who, crm = person(by), adapter.display_name
    await db.commit()  # end the read transaction: nothing waits on the CRM inside one

    async def refuse(summary: str, message: str):
        await _refused(db, clinic, who, "crm_connection_changed", f"Tried to change the {crm} connection: {summary}",
                       target=location_id)
        raise InvalidRequest(message)

    crm_timezone, checked = None, False
    try:
        crm_timezone = await adapter.account_timezone(api_key=api_key, account_ref=location_id)
    except CredentialsRejected:
        await refuse(f"{crm} refused the key for location {location_id}",
                     f"{crm} refused this key for location {location_id}. Check the key and the location id, "
                     "then save again.")
    except RequestRefused:  # NotFound included: no such location for this key
        await refuse(f"{crm} has no location {location_id} for this key",
                     f"{crm} has no location {location_id} for this key. Check the location id, then save again.")
    except CANNOT_ASK as exc:
        _unchecked(clinic, crm, exc)
    else:
        checked = await _calendar_is_the_locations(adapter, clinic, refuse, api_key=api_key, location_id=location_id,
                                                   calendar_id=calendar_id)

    clinic = await _still_on(db, clinic)
    connection = connection_for(clinic, CRM)
    old_location, old_calendar = connection.account_ref, credential(connection, "calendar_id")
    changed = []
    if old_location != location_id:
        changed.append(f"location from {old_location or 'none'} to {location_id}")
    if old_calendar != calendar_id:
        changed.append(f"calendar from {old_calendar or 'none'} to {calendar_id}")
    if credential(connection, "api_key") != api_key:
        changed.append("key")
    if not changed:
        # The same key, location and calendar, saved again once set right in the CRM itself: a
        # first load waiting for them is tested again.
        if checked and await first_load.keys_saved(db, clinic):
            await db.commit()
            await line_queue.ring_first_load(clinic.id)
        return {"checked": checked, "message": "Nothing changed."}

    connection.credentials = {**(connection.credentials or {}),
                              **encrypted({"api_key": api_key, "calendar_id": calendar_id})}
    connection.account_ref = location_id
    if not connection.webhook_secret:
        connection.webhook_secret = encrypt_secret(new_webhook_secret())
    _keys_changed(connection, by)
    start_again = await first_load.keys_saved(db, clinic)
    what = changed[0] if len(changed) == 1 else ", ".join(changed[:-1]) + " and " + changed[-1]
    record_event(db, by=who, action="crm_connection_changed", category="settings",
                 summary=f"Changed the {crm} {what}" + ("" if checked else f" ({crm} could not check it)"),
                 target=location_id, clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await db.commit()
    if start_again:
        await line_queue.ring_first_load(clinic.id)
    await _pages_changed(clinic)

    message = (f"{crm} accepted the key, location {location_id} and calendar {calendar_id}." if checked else
               f"Saved, but {crm} could not be asked to check them.")
    if is_timezone(crm_timezone) and not same_clock(crm_timezone, clinic.clinic_timezone):
        message += (f" {crm} keeps this location's appointment times in {crm_timezone}, but the clinic's timezone "
                    f"is {clinic.clinic_timezone}: change the clinic's timezone to {crm_timezone}. Until then the "
                    "clinic's changes are held, not lost.")
    return {"checked": checked, "message": message}


async def _calendar_is_the_locations(adapter, clinic: RegisteredClinics, refuse, *, api_key: str, location_id: str,
                                     calendar_id: str) -> bool:
    """True when the CRM says the calendar is the location's; refuses when it says it is not, or
    that there is no such calendar; False (unchecked) when it gives no clear answer."""
    crm = adapter.display_name
    try:
        owner = await adapter.calendar_account(api_key=api_key, account_ref=location_id, calendar_ref=calendar_id)
    except NotFoundError:
        await refuse(f"{crm} has no calendar {calendar_id}",
                     f"{crm} has no calendar {calendar_id}. Check the calendar id, then save again.")
    except CANNOT_ASK as exc:
        # A refused or unexpected answer about the calendar alone is not clear enough to refuse:
        # the key already worked for the location.
        _unchecked(clinic, crm, exc)
        return False
    if owner is None:
        return False
    if owner != location_id:
        await refuse(f"calendar {calendar_id} belongs to another location",
                     f"Calendar {calendar_id} belongs to another {crm} location, not {location_id}. Choose a calendar "
                     "of this location, then save again.")
    return True


def _keys_changed(connection: ClinicIntegrations, by: Users) -> None:
    connection.keys_changed_at = _now()
    connection.keys_changed_by = by.id


def _unchecked(clinic: RegisteredClinics, provider: str, exc: Exception) -> None:
    logger.warning("New keys saved unchecked: the provider could not be asked",
                   extra={"clinic_id": str(clinic.id), "provider": provider, "reason": type(exc).__name__})


async def _refused(db, clinic: RegisteredClinics, who, action: str, summary: str, *, target: str | None = None) -> None:
    record_event(db, by=who, action=action, category="settings", summary=summary, target=target, status="refused",
                 clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await db.commit()


# ------------------------------------------------------------------ chair map

async def change_chair_map(db, clinic: RegisteredClinics, *, chair_map: dict, by: Users) -> None:
    """Which CRM calendar books which chairs, per appointment status. Changes held for a
    calendar that had no chair go through at their next retry."""
    _must_be_on(clinic)
    _not_installed(clinic, "chair map to type: its chairs are matched under Chairs and dentists")
    if chair_map == (clinic.operatory_calendar_map or {}):
        return
    clinic.operatory_calendar_map = chair_map
    record_event(db, by=person(by), action="chair_map_changed", category="settings", summary="Changed the chair map",
                 clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await db.commit()
    await _pages_changed(clinic)


# ------------------------------------------------------------------ the dental system's changes

async def change_computer_name(db, clinic: RegisteredClinics, *, computer_name: str | None, by: Users) -> dict:
    """The computer that sends the dental system's changes to FumiSync (OpenDental: the server
    running its API Service), typed by the clinic (owner, 2026-12-08). FumiSync tells the system
    to send them from it once the clinic's first load is finished; saving the same name again
    asks again. None removes it, and the system stops sending."""
    _must_be_on(clinic)
    _not_installed(clinic, "computer to name")
    system = practice_system_name(clinic)
    if await practice_changes.shares_database(db, clinic):
        raise InvalidRequest(f"Your DSO's clinics share one {system} database: the DSO's owner sets the computer "
                             "that sends its changes, on the DSO's settings.")
    clinic = await _still_on(db, clinic)
    practice = connection_for(clinic, PRACTICE)
    old, was_connected = practice.computer_name, practice.changes_connected_at is not None
    if computer_name != old:
        practice.computer_name = computer_name
        practice.changes_check_at = None
        if computer_name is None:
            summary = f"Removed the computer that sends {system}'s changes ({old})"
            await practice_changes.computer_removed(db, clinic)  # a stop owed, saved with the removal
        elif old is None:
            summary = f"Set the computer that sends {system}'s changes to {computer_name}"
        else:
            summary = f"Changed the computer that sends {system}'s changes from {old} to {computer_name}"
        record_event(db, by=person(by), action="practice_computer_changed", category="settings", summary=summary,
                     target=computer_name or old, clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await db.commit()

    if computer_name is None:
        if old is not None and not await practice_changes.after_computer_removed(db, clinic.id,
                                                                                 was_connected=was_connected):
            return {"connected": False, "message": f"Removed. {system} could not be reached to stop sending its "
                                                   "changes: FumiSync stops them within the hour."}
        return {"connected": False, "message": f"Removed. {system} does not send its changes to FumiSync."}
    outcome = await practice_changes.connect(db, clinic.id)
    if outcome is None:
        message = (f"Saved. {system} starts sending its appointment changes to FumiSync once the clinic's first "
                   "load is finished.")
    elif outcome.connected is None and outcome.busy:
        message = f"Saved, but {system} is busy right now. FumiSync tries again within minutes."
    elif outcome.connected is None:
        message = f"Saved, but {system} could not be reached. FumiSync tries again within the hour."
    elif not outcome.connected:
        message = f"Saved, but {outcome.problem}"
    elif outcome.problem:
        message = f"Saved. {outcome.problem}"
    else:
        message = (f"Saved. {system} now sends its appointment changes to FumiSync from {computer_name}. Change any "
                   f"appointment in {system} to check: this page then shows when the change arrived.")
    return {"connected": bool(outcome and outcome.connected), "message": message}


# ------------------------------------------------------------------ name and timezone

async def change_clinic_details(db, clinic: RegisteredClinics, *, by: Users, clinic_name: str | None = None,
                                clinic_timezone: str | None = None) -> None:
    _must_be_on(clinic)
    who = person(by)
    renamed = clinic_name is not None and clinic_name != clinic.clinic_name
    moved = clinic_timezone is not None and clinic_timezone != clinic.clinic_timezone
    if not renamed and not moved:
        return
    if renamed and clinic.dso_id is None and await db.scalar(select(RegisteredClinics.id).where(
            RegisteredClinics.owner_id == clinic.owner_id, RegisteredClinics.dso_id.is_(None),
            RegisteredClinics.clinic_name == clinic_name, RegisteredClinics.id != clinic.id).limit(1)):
        raise Conflict(f"You already have a clinic named {clinic_name}")
    if moved:
        await _check_crm_clock(db, clinic, clinic_timezone, who)

    clinic = await _still_on(db, clinic)
    old_name, old_timezone = clinic.clinic_name, clinic.clinic_timezone
    if renamed:
        clinic.clinic_name = clinic_name
        record_event(db, by=who, action="clinic_renamed", category="settings",
                     summary=f"Renamed the clinic from {old_name} to {clinic_name}", target=clinic_name,
                     clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    if moved:
        clinic.clinic_timezone = clinic_timezone
        record_event(db, by=who, action="clinic_timezone_changed", category="settings",
                     summary=f"Changed the timezone from {old_timezone} to {clinic_timezone}", target=clinic_timezone,
                     clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    try:
        await db.commit()
    except IntegrityError as exc:  # another request gave a clinic of this owner the name first
        await db.rollback()
        raise Conflict(f"You already have a clinic named {clinic_name}") from exc
    await _pages_changed(clinic, shown_everywhere=True)


async def _check_crm_clock(db, clinic: RegisteredClinics, clinic_timezone: str, who) -> None:
    """Refuse a timezone the CRM location does not keep. When the CRM cannot say, the change
    goes through (as at registration); the line asks again before it sends anything."""
    adapter = crm_adapter_for(clinic.crm_type)
    connection = clinic.connection(CRM)
    api_key = credential(connection, "api_key")
    if adapter is None or connection is None or not api_key or not connection.account_ref:
        return
    await db.commit()  # end the read transaction: nothing waits on the CRM inside one
    crm_timezone = await crm_clock.crm_timezone(
        adapter, api_key=api_key, account_ref=connection.account_ref,
        log_extra={"clinic_id": str(clinic.id), "crm": adapter.name, "clinic_timezone": clinic_timezone})
    if crm_timezone is None or same_clock(crm_timezone, clinic_timezone):
        return
    crm = adapter.display_name
    await _refused(db, clinic, who, "clinic_timezone_changed",
                   f"Tried to change the timezone to {clinic_timezone}: {crm} keeps this location's times in {crm_timezone}",
                   target=clinic_timezone)
    raise InvalidRequest(
        f"{crm} keeps this location's appointment times in {crm_timezone}, so appointments would be booked at the "
        f"wrong time in {clinic_timezone}. Choose {crm_timezone}, or change the location's timezone in {crm} first.")


# ------------------------------------------------------------------ webhook secret

async def rotate_webhook_secret(db, clinic: RegisteredClinics, *, by: Users) -> dict:
    """A new webhook secret, to paste into the CRM workflow (the webhook setup page shows it
    too). The old one stops at once: a secret still accepted after it is replaced is a way in
    (the owner's decision of 2026-12-06). Until the new one is pasted, the CRM's webhooks are
    refused, so the whole team is told in the app, in the same commit as the new secret: the
    secret never changes without the team hearing of it. The notice closes once the CRM sends
    the new secret (crm_webhook_service.secret_accepted)."""
    _must_be_on(clinic)
    connection = connection_for(clinic, CRM)
    now, secret = _now(), new_webhook_secret()
    connection.webhook_secret = encrypt_secret(secret)
    connection.secret_changed_at = now
    connection.secret_changed_by = by.id
    crm, system = crm_name(clinic.crm_type), practice_system_name(clinic)
    record_event(db, by=person(by), action="webhook_secret_rotated", category="settings",
                 summary="Made a new webhook secret; the old one stopped working", clinic_id=clinic.id,
                 entity_type="clinic", entity_id=clinic.id)
    await sync_alerts.tell_team(db, clinic, code=WEBHOOK_SECRET_CHANGED, message=(
        f"{by.full_name} made a new webhook secret on {format_local(now, clinic.clinic_timezone)}. The old one has "
        f"stopped working. Paste the new secret into your {crm} workflow now, or appointments booked in {crm} "
        f"won't sync to {system}."))
    await db.commit()
    await _pages_changed(clinic)  # the DSO's clinic list shows the open notice
    return {"webhook_url": webhook_url(clinic), "header_name": WEBHOOK_SECRET_HEADER, "header_value": secret,
            "message": f"The old secret has stopped working. Paste this one into your {crm} workflow now: until "
                       f"you do, appointments booked in {crm} won't sync to {system}."}


# ------------------------------------------------------------------ shared

def _must_be_on(clinic: RegisteredClinics) -> None:
    if clinic.is_disabled:
        raise PermissionDenied("This clinic is switched off. Ask your DSO to switch it on before changing its settings.")


async def _still_on(db, clinic: RegisteredClinics) -> RegisteredClinics:
    """The clinic read again right before a save, and locked until that save commits (SELECT ...
    FOR UPDATE), refused if it was switched off meanwhile. "Switched on" is first checked before
    the provider is asked, and the transaction ends while it is asked: a DSO switching the clinic
    off then would not stop the save without this second look. With the lock, a switch-off that
    comes now waits for the save to finish."""
    fresh = await db.get(RegisteredClinics, clinic.id, populate_existing=True, with_for_update=True)
    if fresh is None:
        raise NotFound("Clinic not found")
    _must_be_on(fresh)
    return fresh


async def _pages_changed(clinic: RegisteredClinics, *, shown_everywhere: bool = False) -> None:
    """Drop cached pages that show what changed. The DSO's clinic list shows whether a clinic's
    settings are complete; the name and timezone also show on its sync-log and billing pages,
    and on the Overview (the clinic's own, and its DSO's, which counts days on its clock)."""
    if clinic.dso_id:
        await invalidate_dso_clinic_list_cache(dso_id=clinic.dso_id)
    await invalidate_dashboards(clinic_id=clinic.id, dso_id=clinic.dso_id if shown_everywhere else None)
    if shown_everywhere:
        await invalidate_hot_sync_log_cache(dso_id=clinic.dso_id, clinic_id=clinic.id)
        await invalidate_billing_scope(clinic_id=clinic.id, dso_id=clinic.dso_id)
