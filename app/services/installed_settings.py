"""The settings of a clinic whose dental system FumiSync reaches through a sync program on the
clinic's server (Dentrix, Eaglesoft, Dentrix Enterprise: app.domain.dental_systems; owner
2026-12-16), and how far its setup has come.

Its setup, as the settings page shows it:
1. The clinic registers (its practice_installs row is saved with it).
2. FumiSync's team gets an install key for the clinic's server and saves it
   (tools.installed_systems save-key). FumiSync then emails it to the clinic's IT, unless the
   program is installed on a session; the clinic can send it again from the page.
   A session: Dentrix Enterprise is always installed on one (our install partner's team, with the
   clinic's IT), and so is a clinic that chose FumiSync's team at registration, or that asks for
   one on the page. FumiSync's team books it with the clinic's IT (tools.installed_systems book).
3. The clinic's IT installs the program.
4. FumiSync's team links the clinic to it, checked (tools.installed_systems link): its managers
   get an email and its team a bell.
5. The clinic matches its chairs to its CRM calendars, and picks the dentist for each calendar's
   bookings. Saving starts its first load (services.first_load): every appointment of the next 60
   days, then its changes (services.practice_polling).

Our team hears of what it must do through internal alerts (sync_alerts; listed by tools.sync_line
and tools.installed_systems waiting): a new install needs a key, a session is asked for, a new key
is asked for. Each closes when it is done.

The install key shows in full on the page until the clinic is linked, to the clinic's whole team,
as the webhook secret does (owner, 2026-12-06); then only its last four characters.

No provider is called inside a database transaction: the read transaction ends first.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select

from app.config import settings
from app.domain.appointment_status import BROKEN, COMPLETE, SCHEDULED
from app.domain.dental_systems import FUMISYNC_TEAM, installed_with_team, is_installed
from app.domain.errors import CredentialsRejected, IntegrationError
from app.infrastructure import line_queue
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.crm.registry import crm_adapter_for, crm_name
from app.integrations.practice.registry import practice_provider, practice_system_for, practice_system_name
from app.models.entities import ClinicFirstLoad, PracticeInstall, RegisteredClinics, UserNotification
from app.security.encryption import decode_secret
from app.services import account_emails, first_load, sync_alerts
from app.services.audit_logs import Actor, person, record_event
from app.services.clinic_connections import CRM, PRACTICE, credential, is_complete
# The settings page's own checks; clinic_settings imports this module only inside settings_page.
from app.services.clinic_settings import _must_be_on, _pages_changed, _still_on
from app.services.errors import Conflict, InvalidRequest, NotFound, OperationFailed

logger = logging.getLogger(__name__)

CANNOT_ASK = (IntegrationError, CircuitBreakerOpenError)

# Where the clinic's setup is (the settings page shows one stage at a time).
INSTALL = "install"   # its IT installs the program with the install key
BOOKED = "booked"     # the program is installed on a session (booked, or being booked)
CHAIRS = "chairs"     # linked: the clinic matches its chairs to its calendars
LIVE = "live"         # chairs matched: the first load, then the changes

# Internal alerts: what our team must do.
KEY_NEEDED = "install_key_needed"
SESSION_ASKED = "install_session_asked"
NEW_KEY_ASKED = "install_new_key_asked"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ reading

async def install_of(db, clinic: RegisteredClinics, *, lock: bool = False) -> PracticeInstall:
    """The clinic's install. Raises NotFound when its dental system is not installed on its server."""
    install = None
    if is_installed(practice_provider(clinic)):
        query = select(PracticeInstall).where(PracticeInstall.clinic_id == clinic.id)
        install = await db.scalar(query.with_for_update() if lock else query)
    if install is None:
        raise NotFound("This clinic's dental system is not installed on its server")
    return install


def is_linked(clinic: RegisteredClinics, install: PracticeInstall) -> bool:
    return install.linked_at is not None and is_complete(clinic.connection(PRACTICE))


def on_a_session(clinic: RegisteredClinics, install: PracticeInstall) -> bool:
    """The program is installed on a session, not by the clinic's IT alone."""
    return (installed_with_team(practice_provider(clinic)) or install.installer == FUMISYNC_TEAM
            or install.session_asked_at is not None or install.session_at is not None)


def chairs_matched(clinic: RegisteredClinics) -> bool:
    raw = clinic.operatory_calendar_map
    practice = clinic.connection(PRACTICE)
    return bool(isinstance(raw, dict) and raw.get(SCHEDULED)) and bool(practice is not None and practice.dentists)


def stage_of(clinic: RegisteredClinics, install: PracticeInstall) -> str:
    if not is_linked(clinic, install):
        return BOOKED if on_a_session(clinic, install) else INSTALL
    return LIVE if chairs_matched(clinic) else CHAIRS


def _key(install: PracticeInstall) -> str | None:
    try:
        return decode_secret(install.install_key) if install.install_key else None
    except Exception:  # an unreadable key is as good as none: our team saves it again
        logger.exception("Unreadable install key", extra={"clinic_id": str(install.clinic_id)})
        return None


async def view(db, clinic: RegisteredClinics) -> dict:
    """The settings page's part about the install."""
    install = await install_of(db, clinic)
    practice = clinic.connection(PRACTICE)
    key, linked = _key(install), is_linked(clinic, install)
    load = await db.scalar(select(ClinicFirstLoad).where(ClinicFirstLoad.clinic_id == clinic.id))
    return {
        "stage": stage_of(clinic, install),
        "installer": install.installer,
        "with_team": installed_with_team(practice_provider(clinic)),
        "it": ({"name": install.it_name, "email": install.it_email, "phone": install.it_phone}
               if install.it_email else None),
        "install_key": None if linked else key,
        "install_key_end": key[-4:] if key else None,
        "download_url": settings.sync_program_download_url or None,
        "registered_at": install.created_at,
        "key_saved_at": install.key_saved_at,
        "key_emailed_at": install.key_emailed_at,
        "session_asked_at": install.session_asked_at,
        "session_at": install.session_at,
        "linked_at": install.linked_at,
        "chairs_matched_at": load.created_at if load is not None and chairs_matched(clinic) else None,
        "loaded_at": practice.first_load_done_at if practice is not None else None,
        # When the last read of the system's changes that worked began.
        "last_read_at": (practice.changes_owed_from
                         if practice is not None and practice.changes_connected_at is not None else None),
    }


# ------------------------------------------------------------------ the IT contact and the key

async def change_it_contact(db, clinic: RegisteredClinics, *, name: str, email: str, phone: str | None,
                            by) -> None:
    _must_be_on(clinic)
    install = await install_of(db, clinic, lock=True)
    if (install.it_name, install.it_email, install.it_phone) == (name, email, phone):
        await db.commit()
        return
    install.it_name, install.it_email, install.it_phone = name, email, phone
    record_event(db, by=person(by), action="it_contact_changed", category="settings",
                 summary=f"Changed the IT contact to {name} ({email})", target=email, clinic_id=clinic.id,
                 entity_type="clinic", entity_id=clinic.id)
    await db.commit()
    await _pages_changed(clinic)


async def queue_key_email(db, clinic: RegisteredClinics, install: PracticeInstall, *, sender: str | None) -> bool:
    """Queue the install key email to the clinic's IT, in the caller's transaction. False when
    there is no key or no IT email. sender: who on the clinic's team sends it; None: FumiSync,
    once the key is ready. The caller commits, then rings the email worker."""
    key = _key(install)
    if not key or not install.it_email:
        return False
    await account_emails.queue(db, to=install.it_email, kind="install_key", replace_key=f"install_key:{clinic.id}",
                               data={"it_name": install.it_name or "there", "sender": sender,
                                     "clinic": clinic.clinic_name, "practice_system": practice_system_name(clinic),
                                     "key": key, "download_url": settings.sync_program_download_url or None})
    install.key_emailed_at = _now()
    return True


async def email_install_key(db, clinic: RegisteredClinics, *, by) -> dict:
    """Send the install key to the clinic's IT (again)."""
    _must_be_on(clinic)
    install = await install_of(db, clinic, lock=True)
    system = practice_system_name(clinic)
    if is_linked(clinic, install):
        raise Conflict(f"The sync program is already installed: FumiSync is connected to the clinic's {system} server.")
    if not _key(install):
        raise Conflict("FumiSync's team has not added this server's install key yet. It is emailed to your IT as soon "
                       "as it is ready.")
    if not install.it_email:
        raise Conflict("Add your IT contact first: the key is emailed to them.")
    who = person(by)
    await queue_key_email(db, clinic, install, sender=who.name)
    record_event(db, by=who, action="install_key_emailed", category="settings",
                 summary=f"Emailed the install key to {install.it_name} ({install.it_email})", target=install.it_email,
                 clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await db.commit()
    await line_queue.ring_account_emails()
    await _pages_changed(clinic)
    return {"message": f"Sent to {install.it_name} at {install.it_email}."}


# ------------------------------------------------------------------ asking our team

async def ask_for_session(db, clinic: RegisteredClinics, *, note: str | None, by) -> dict:
    """The clinic asks FumiSync's team to install the program on a session with its IT, or to
    move the session booked."""
    _must_be_on(clinic)
    install = await install_of(db, clinic, lock=True)
    system = practice_system_name(clinic)
    if is_linked(clinic, install):
        raise Conflict("The sync program is already installed. Moving to a new server? Ask for a new install key.")
    if not install.it_email:
        raise Conflict("Add your IT contact first: FumiSync's team books the session with them.")
    moving = install.session_at is not None
    install.session_asked_at = _now()
    who = person(by)
    record_event(db, by=who, action="install_session_asked", category="settings",
                 summary="Asked to change the install session's time" if moving else
                 "Asked FumiSync's team to install the sync program on a session",
                 clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await db.commit()
    await _pages_changed(clinic)
    await tell_our_team(db, clinic, SESSION_ASKED, " ".join(filter(None, (
        f"{clinic.clinic_name} ({system}) asks for {'another time for its' if moving else 'an'} install session.",
        f"Booked now: {install.session_at.isoformat()}." if moving else None,
        f"IT: {_it(install)}.", f"Asked by {who.name} ({who.email})." if who.email else f"Asked by {who.name}.",
        f"Note: {note}" if note else None,
        "Book it, then: tools.installed_systems book."))))
    return {"message": f"FumiSync's team emails {install.it_name} at {install.it_email} to "
                       f"{'find another time' if moving else 'book a time'}."}


async def ask_for_new_key(db, clinic: RegisteredClinics, *, note: str | None, by) -> dict:
    """The clinic moves to a new server: it needs a new install key."""
    _must_be_on(clinic)
    install = await install_of(db, clinic)
    system = practice_system_name(clinic)
    who = person(by)
    record_event(db, by=who, action="install_new_key_asked", category="settings",
                 summary="Asked for a new install key, for a new server", clinic_id=clinic.id, entity_type="clinic",
                 entity_id=clinic.id)
    await db.commit()
    await tell_our_team(db, clinic, NEW_KEY_ASKED, " ".join(filter(None, (
        f"{clinic.clinic_name} ({system}) moves to a new server and needs a new install key.",
        f"IT: {_it(install)}." if install.it_email else "No IT contact saved.",
        f"Asked by {who.name} ({who.email})." if who.email else f"Asked by {who.name}.",
        f"Note: {note}" if note else None,
        "Then: tools.installed_systems save-key."))))
    to = f" to {install.it_name} at {install.it_email}" if install.it_email else ""
    return {"message": f"FumiSync's team sends a new install key{to}. Until the program runs on the new server, "
                       f"{system}'s changes wait."}


async def tell_our_team(db, clinic: RegisteredClinics, code: str, message: str) -> None:
    """An internal alert (sync_alerts); never fails the caller, whose change is already saved."""
    try:
        await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.INTERNAL, code=code, message=message)
    except Exception:
        await db.rollback()
        logger.exception("Could not tell our team", extra={"clinic_id": str(clinic.id), "code": code})


async def new_install(db, clinic: RegisteredClinics, install: PracticeInstall) -> None:
    """A clinic registered with a system installed on its server: our team gets it a key, and books
    a session when it is installed on one. After the clinic's commit."""
    system = practice_system_name(clinic)
    session = on_a_session(clinic, install)
    await tell_our_team(db, clinic, KEY_NEEDED, " ".join(filter(None, (
        f"{clinic.clinic_name} registered with {system}: get its server an install key, then "
        "tools.installed_systems save-key.",
        f"Installed on a session: book it with its IT ({_it(install)}), then tools.installed_systems book."
        if session else f"FumiSync emails the key to its IT ({_it(install)})." if install.it_email else
        "No IT contact: the clinic copies the key from its settings page."))))


def _it(install: PracticeInstall) -> str:
    parts = [install.it_name, install.it_email, install.it_phone]
    return ", ".join(part for part in parts if part) or "none saved"


# ------------------------------------------------------------------ chairs and dentists

async def chair_choices(db, clinic: RegisteredClinics) -> dict:
    """What the clinic chooses from: its chairs and dentists, read from its dental system now, and
    its CRM calendars (None when the CRM does not list them: the page asks for the calendar id)."""
    install = await install_of(db, clinic)
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    if not is_linked(clinic, install):
        raise Conflict(f"FumiSync is not connected to the clinic's {system} server yet: its chairs are read from there.")
    chosen = _chosen_calendars(clinic)
    practice = clinic.connection(PRACTICE)
    dentists_chosen = dict(practice.dentists or {}) if practice is not None else {}
    await db.commit()  # end the read transaction: nothing waits on a provider inside one
    chairs, dentists = await _read_chairs(clinic)
    calendars = await _read_calendars(clinic)
    return {
        "system": system,
        "crm": crm,
        # Switched-off chairs only when they are mapped: so they can be taken off.
        "chairs": [{"id": chair.chair_id, "code": chair.code, "name": chair.name, "active": chair.active,
                    "calendar_id": chosen.get(chair.chair_id)}
                   for chair in chairs if chair.active or chair.chair_id in chosen],
        "dentists": [{"id": dentist.provider_id, "name": dentist.name} for dentist in dentists],
        "calendars": None if calendars is None else [{"id": cid, "name": name} for cid, name in calendars],
        "chosen_dentists": dentists_chosen,
    }


def _chosen_calendars(clinic: RegisteredClinics) -> dict[int, str]:
    """{chair: calendar} from the map's scheduled rows."""
    raw = clinic.operatory_calendar_map if isinstance(clinic.operatory_calendar_map, dict) else {}
    chosen: dict[int, str] = {}
    for row in raw.get(SCHEDULED, []) or []:
        for chair in row.get("operatories", []) or []:
            chosen.setdefault(chair, row.get("calendar_id"))
    return chosen


async def _read_chairs(clinic: RegisteredClinics):
    system = practice_system_name(clinic)
    try:
        practice = practice_system_for(clinic)
        return await practice.chairs(), await practice.dentists()
    except CredentialsRejected as exc:
        raise Conflict(f"{system} does not let FumiSync reach the clinic right now. Contact FumiSync: our team "
                       "checks the connection.") from exc
    except CANNOT_ASK as exc:
        logger.warning("Chairs not read", extra={"clinic_id": str(clinic.id), "reason": type(exc).__name__})
        raise OperationFailed(f"{system} could not be read just now. Try again in a minute.") from exc


async def _read_calendars(clinic: RegisteredClinics) -> list[tuple[str, str]] | None:
    adapter, connection = crm_adapter_for(clinic.crm_type), clinic.connection(CRM)
    api_key = credential(connection, "api_key")
    if adapter is None or connection is None or not api_key or not connection.account_ref:
        return None
    try:
        return await adapter.calendars(api_key=api_key, account_ref=connection.account_ref)
    except CANNOT_ASK as exc:  # the page asks for calendar ids instead
        logger.warning("CRM calendars not read", extra={"clinic_id": str(clinic.id), "reason": type(exc).__name__})
        return None


async def save_chairs(db, clinic: RegisteredClinics, *, chairs: dict[int, str], dentists: dict[str, int],
                      by) -> dict:
    """Which CRM calendar each chair books onto (chairs left out book nothing), and the dentist on
    each calendar's bookings. Checked against the dental system and the CRM when they answer;
    saved unchecked when they cannot. Starts the first load when it has not started."""
    _must_be_on(clinic)
    install = await install_of(db, clinic)
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    if not is_linked(clinic, install):
        raise Conflict(f"FumiSync is not connected to the clinic's {system} server yet: its chairs are read from there.")
    calendars_used = set(chairs.values())
    missing = calendars_used - set(dentists)
    if missing:
        raise InvalidRequest(f"Choose the dentist for bookings from every calendar a chair books onto. "
                             f"{system} needs one on every appointment.")
    dentists = {calendar: dentist for calendar, dentist in dentists.items() if calendar in calendars_used}
    await db.commit()  # end the read transaction: nothing waits on a provider inside one
    await _check_choices(clinic, chairs, dentists)

    clinic = await _still_on(db, clinic)
    practice = clinic.connection(PRACTICE)
    by_calendar: dict[str, list[int]] = {}
    for chair, calendar in sorted(chairs.items()):
        by_calendar.setdefault(calendar, []).append(chair)
    rows = [{"calendar_id": calendar, "operatories": ops} for calendar, ops in sorted(by_calendar.items())]
    raw = clinic.operatory_calendar_map if isinstance(clinic.operatory_calendar_map, dict) else {}
    # The same chairs for every status: a CRM change is booked into the chairs its status maps
    # (booking_rules.chairs_for), so a visit cancelled or done in the CRM reaches the same chair;
    # and from the dental system, a visit that turns cancelled or done stays on its calendar.
    new_map = {status: [dict(row) for row in rows] for status in (SCHEDULED, BROKEN, COMPLETE)}
    changed = new_map != raw or dict(practice.dentists or {}) != dentists
    if changed:
        clinic.operatory_calendar_map = new_map
        practice.dentists = dentists
        record_event(db, by=person(by), action="chair_map_changed", category="settings",
                     summary=f"Matched {len(chairs)} {system} chair{'s' if len(chairs) != 1 else ''} to {crm} calendars",
                     clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    start = await first_load.keys_saved(db, clinic)  # a first load not yet started, or waiting: tested now
    await db.commit()
    if start:
        await line_queue.ring_first_load(clinic.id)
    if changed or start:
        await _pages_changed(clinic)
    if start:
        return {"started": True, "message": f"Saved. FumiSync is copying every appointment of the next 60 days from "
                                            f"{system} to {crm}: this page shows how far it has come."}
    return {"started": False, "message": "Saved." if changed else "Nothing changed."}


async def _check_choices(clinic: RegisteredClinics, chairs: dict[int, str], dentists: dict[str, int]) -> None:
    """Refuse a chair, dentist or calendar the systems say they do not have. Neither answering is
    no reason to refuse: the page only offers what they listed."""
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    try:
        practice = practice_system_for(clinic)
        known_chairs = {chair.chair_id for chair in await practice.chairs()}
        known_dentists = {dentist.provider_id for dentist in await practice.dentists()}
    except CANNOT_ASK as exc:
        logger.warning("Chairs saved unchecked", extra={"clinic_id": str(clinic.id), "reason": type(exc).__name__})
    else:
        if set(chairs) - known_chairs:
            raise InvalidRequest(f"{system} has no such chair: reload the page to see its chairs now.")
        if set(dentists.values()) - known_dentists:
            raise InvalidRequest(f"That dentist no longer works in {system}: reload the page and choose another.")
    calendars = await _read_calendars(clinic)
    if calendars is not None and set(chairs.values()) - {calendar_id for calendar_id, _ in calendars}:
        raise InvalidRequest(f"{crm} has no such calendar for this clinic: reload the page to see its calendars now.")


# ------------------------------------------------------------------ our team (tools.installed_systems)

async def linked(db, clinic: RegisteredClinics, install: PracticeInstall, *, by: Actor) -> None:
    """FumiSync's team linked the clinic: its managers are emailed and its team gets a bell, in the
    caller's transaction. The caller commits, then rings the email worker."""
    system, crm = practice_system_name(clinic), crm_name(clinic.crm_type)
    words = (f"FumiSync is connected to {clinic.clinic_name}'s {system} server. Match its chairs to {crm} calendars "
             "on the clinic's settings to start syncing.")
    for user in await sync_alerts.clinic_team(db, clinic):
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind="dental_server_connected", clinic_id=clinic.id,
                                message=words))
    link = f"{settings.frontend_base_url}/clinic/{clinic.id}/settings"
    for user in await sync_alerts.clinic_managers(db, clinic):
        if user.email:
            await account_emails.queue(db, to=user.email, kind="dental_server_connected", data={
                "name": user.full_name or "there", "clinic": clinic.clinic_name, "practice_system": system,
                "crm": crm, "link": link})
    record_event(db, by=by, action="dental_server_connected", category="settings",
                 summary=f"Connected the clinic's {system} server", clinic_id=clinic.id, entity_type="clinic",
                 entity_id=clinic.id)
