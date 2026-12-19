"""A clinic's eligibility settings: switching checks on and off, how they run, and which insurer
each of its carriers is (the owner's approved settings design, 2026-12-15).

Who may do what:
- The clinic's whole team sees the page (page, insurers_page).
- Only the clinic's admin switches eligibility on or off, or changes the NPI (switch_on,
  switch_off, change_npi): insurers treat every check as the clinic's own, so each of these is
  the clinic's word to them.
- Its admins and managers change how checks run, who hears about one that needs fixing, and
  whether the day of a covered check is written to the dental system (change), and choose the
  insurer a carrier is (choose_insurer). The controller checks that (rbac.require_clinic_manage),
  as for the clinic's other settings.
No DSO role opens any of it, and a switched-off clinic's settings cannot be changed.

Switching on takes three things, once:
1. The clinic's NPI. Its check digit is checked first; then the national registry is read
   (app.integrations.npi), and a number it does not hold, or holds as deactivated, is refused:
   every insurer would reject every check, and a rejected check is still paid for.
2. The admin's permission to check under that NPI, on the current eligibility terms
   (app.domain.agreements). Kept for good as a final row (eligibility_permissions): who, when,
   which number, and what the registry showed for it. One per clinic, number and terms version:
   switching off and on again asks nothing new, and needs no registry; another NPI asks again.
3. Whether FumiSync also checks by itself, or only when a person asks.

The registry is never asked inside a database transaction: the read ends first, and the clinic
is read again, locked, before anything is saved.

Every change goes in the clinic's audit log (category settings) as who changed what.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.domain import agreements as docs
from app.domain import check_timing, eligibility
from app.domain import insurers as insurer_rule
from app.domain.appointment_status import SCHEDULED
from app.domain.errors import IntegrationError
from app.domain.insurers import Payer
from app.domain.npi import Registered, is_npi
from app.infrastructure import line_queue
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.eligibility.registry import payer_directory
from app.integrations.npi.registry import npi_registry
from app.integrations.practice.registry import (
    practice_provider, practice_system_name, reads_insurance, writes_verification,
)
from app.models.entities import (
    Appointments, ClinicEligibility, ClinicInsurer, EligibilityCheck, EligibilityPermission, RegisteredClinics,
    RoleType, Users,
)
from app.security.rbac import get_clinic_role
from app.services import clinic_time
from app.services.agreements import NOT_SEEN, Seen, Signer
from app.services.audit_logs import record_event
from app.services.clinic_settings import _must_be_on, _still_on
from app.services.eligibility import checks, insurers, notices
from app.services.errors import Conflict, InvalidRequest, NotFound, OperationFailed, PermissionDenied, ServiceError

logger = logging.getLogger(__name__)

CANNOT_ASK = (IntegrationError, CircuitBreakerOpenError)  # whatever stops an outside list from answering
CHECK_HOURS = check_timing.CHECK_HOURS
SEARCH_FROM = 2  # letters: a shorter search returns the clearinghouse's whole list, nearest to nothing

NOT_AN_NPI = "That is not a valid NPI. Check the 10 digits against your clinic's records."
NO_SUCH_NPI = "The national NPI registry has no record of this NPI. Check the number against your clinic's records."
DEACTIVATED = ("The national NPI registry lists this NPI as deactivated, so insurers will not answer checks under "
               "it. Use the clinic's active NPI.")
REGISTRY_DOWN = "The national NPI registry could not be reached just now. Try again in a few minutes."
PERMISSION_NEEDED = ("Your permission is needed before FumiSync can check insurance under this NPI. Read the "
                     "eligibility terms and tick the box.")
TERMS_UPDATED = "The eligibility terms were updated while you were reading them. Reload the page to read the new version."
ALREADY_ON = "Eligibility is already on for this clinic under another NPI. Change the NPI in its settings."
CHANGED_MEANWHILE = "Someone else changed these settings at the same moment. Reload the page and try again."
LIST_DOWN = "The list of insurers could not be searched just now. Try again in a minute."
NOT_LISTED = "That insurer is no longer in the list. Search again and choose it from the results."


# ------------------------------------------------------------------ the page

async def page(db, clinic: RegisteredClinics, *, viewer: Users) -> dict:
    """What the clinic's team sees under Settings, Eligibility. No row yet: never switched on,
    shown with what a new clinic starts with."""
    chosen = await checks.settings_for(db, clinic.id)
    role = await get_clinic_role(db, viewer.id, clinic.id)
    permission = await _permission(db, clinic.id, chosen.npi) if chosen is not None and chosen.npi else None
    to_choose = await db.scalar(select(func.count()).select_from(ClinicInsurer).where(
        ClinicInsurer.clinic_id == clinic.id, ClinicInsurer.state != insurer_rule.MATCHED))
    can_write = writes_verification(practice_provider(clinic))
    return {
        "available": reads_insurance(practice_provider(clinic)),
        "enabled": bool(chosen is not None and chosen.enabled),
        "can_switch": bool(role is not None and role.role == RoleType.ADMIN),
        "can_edit": bool(role is not None and role.role in (RoleType.ADMIN, RoleType.MANAGER)),
        "dental_system": practice_system_name(clinic),
        "terms_version": docs.ELIGIBILITY_TERMS_VERSION,
        "automatic": chosen.automatic if chosen is not None else True,
        "check_hour": chosen.check_hour if chosen is not None else check_timing.CHECK_HOUR,
        "check_hours": list(CHECK_HOURS),
        "bell": chosen.bell if chosen is not None else True,
        "morning_email": chosen.morning_email if chosen is not None else False,
        "write_back": can_write and (chosen.write_back if chosen is not None else True),
        "write_back_available": can_write,
        "npi": chosen.npi if chosen is not None else None,
        "registered": _registered_out(permission),
        "permission": _permission_out(permission),
        "insurers_to_choose": int(to_choose or 0),
    }


async def look_up_npi(db, clinic: RegisteredClinics, npi: str) -> dict:
    """What the national registry shows for a number, before the admin allows checks under it:
    "is this your clinic?". permission_on_record: the clinic already allowed this number on the
    current terms, so switching on with it asks nothing new."""
    npi = _valid(npi)
    on_record = await _allowed(db, clinic.id, npi) is not None
    await db.commit()  # end the read: nothing waits on the registry inside a transaction
    found = await _ask_registry(npi)
    return {"npi": npi, "found": found is not None, "active": bool(found is not None and found.active),
            "name": found.name if found else None, "kind": found.kind if found else None,
            "speciality": (found.speciality or None) if found else None,
            "address": (found.address or None) if found else None, "permission_on_record": on_record}


# ------------------------------------------------------------------ on, off, and the NPI

async def switch_on(db, clinic: RegisteredClinics, *, by: Users, npi: str, automatic: bool = True,
                    terms_version: str | None = None, seen: Seen = NOT_SEEN) -> dict:
    """Switch eligibility on under this NPI. terms_version: the version of the eligibility terms
    the admin ticked; needed unless the clinic already allowed this number on the current terms.
    A second press that finds it on under the same number changes nothing."""
    _must_be_on(clinic)
    _must_be_available(clinic)
    await _must_be_admin(db, clinic, by, "switch eligibility on")
    npi, signer = _valid(npi), Signer.of(by)
    if _on_under(await checks.settings_for(db, clinic.id), npi):
        return await page(db, clinic, viewer=by)
    shown = await _to_allow(db, clinic, npi, terms_version)
    clinic = await _still_on(db, clinic)  # locked until the commit: two admins at once take turns
    chosen = await checks.settings_for(db, clinic.id)
    if _on_under(chosen, npi):  # switched on while the registry was read: the same press, sent twice
        return await page(db, clinic, viewer=by)
    if chosen is None:
        chosen = ClinicEligibility(id=uuid4(), clinic_id=clinic.id)
        db.add(chosen)
    chosen.enabled, chosen.npi, chosen.automatic, chosen.updated_at = True, npi, bool(automatic), _now()
    name = await _allow(db, clinic, npi, shown, signer, seen)
    how = "FumiSync checks each visit by itself" if automatic else "checks run by hand only"
    record_event(db, by=signer.actor, action="eligibility_switched_on", category="settings",
                 summary=f"Switched insurance eligibility checks on under NPI {npi} ({name}); {how}",
                 clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await _save(db)
    return await page(db, clinic, viewer=by)


async def change_npi(db, clinic: RegisteredClinics, *, by: Users, npi: str, terms_version: str | None = None,
                     seen: Seen = NOT_SEEN) -> dict:
    """Check under another NPI from now on. Asks for the admin's permission again, unless the
    clinic already allowed that number on the current terms."""
    _must_be_on(clinic)
    await _must_be_admin(db, clinic, by, "change the NPI")
    npi, signer = _valid(npi), Signer.of(by)
    chosen = await _on(db, clinic)
    if chosen.npi == npi:
        return await page(db, clinic, viewer=by)
    shown = await _to_allow(db, clinic, npi, terms_version)
    clinic = await _still_on(db, clinic)
    chosen = await _on(db, clinic)
    if chosen.npi == npi:  # changed while the registry was read: the same press, sent twice
        return await page(db, clinic, viewer=by)
    old, chosen.npi, chosen.updated_at = chosen.npi, npi, _now()
    name = await _allow(db, clinic, npi, shown, signer, seen)
    record_event(db, by=signer.actor, action="eligibility_npi_changed", category="settings",
                 summary=f"Changed the NPI for insurance eligibility checks from {old} to {npi} ({name})",
                 clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    await _save(db)
    return await page(db, clinic, viewer=by)


async def switch_off(db, clinic: RegisteredClinics, *, by: Users) -> dict:
    """Stop every check for this clinic: none is planned, and one already waiting is dropped
    when its turn comes (checks.run). The NPI, the choices and the permission are kept, so
    switching back on asks nothing again. The bell's notices about visits to fix are taken out."""
    _must_be_on(clinic)
    await _must_be_admin(db, clinic, by, "switch eligibility off")
    signer = Signer.of(by)
    clinic = await _still_on(db, clinic)
    chosen = await checks.settings_for(db, clinic.id)
    if chosen is None or not chosen.enabled:
        return await page(db, clinic, viewer=by)
    chosen.enabled, chosen.updated_at = False, _now()
    await notices.clear_clinic(db, clinic.id)
    record_event(db, by=signer.actor, action="eligibility_switched_off", category="settings",
                 summary="Switched insurance eligibility checks off", clinic_id=clinic.id, entity_type="clinic",
                 entity_id=clinic.id)
    await _save(db)
    return await page(db, clinic, viewer=by)


# ------------------------------------------------------------------ how checks run

async def change(db, clinic: RegisteredClinics, *, by: Users, automatic: bool | None = None,
                 check_hour: int | None = None, bell: bool | None = None, morning_email: bool | None = None,
                 write_back: bool | None = None) -> dict:
    """Change how checks run, who hears about one that needs fixing, and whether the day of a
    covered check is written to the dental system. Leave out what does not change. Nothing here
    asks an insurer, so no permission is asked again."""
    _must_be_on(clinic)
    signer = Signer.of(by)
    if check_hour is not None and check_hour not in CHECK_HOURS:
        raise InvalidRequest("Choose 6:00, 7:00 or 8:00 AM as the check time.")
    if write_back and not writes_verification(practice_provider(clinic)):
        raise Conflict(f"FumiSync cannot write to {practice_system_name(clinic)} yet, so the day of a check "
                       "cannot be written there.")
    clinic = await _still_on(db, clinic)
    chosen = await _on(db, clinic)
    said = []
    if automatic is not None and automatic != chosen.automatic:
        chosen.automatic = automatic
        said.append("FumiSync checks each visit by itself again" if automatic else "checks now run by hand only")
    if check_hour is not None and check_hour != chosen.check_hour:
        said.append(f"check time {chosen.check_hour}:00 AM to {check_hour}:00 AM")
        chosen.check_hour = check_hour
    if bell is not None and bell != chosen.bell:
        chosen.bell = bell
        said.append(f"bell for the clinic team switched {'on' if bell else 'off'}")
        if not bell:
            await notices.clear_clinic(db, clinic.id)
    if morning_email is not None and morning_email != chosen.morning_email:
        chosen.morning_email = morning_email
        said.append(f"morning email switched {'on' if morning_email else 'off'}")
    if write_back is not None and write_back != chosen.write_back:
        # Switched off: a day already owed is left unwritten when its turn comes (write_back.write).
        chosen.write_back = write_back
        said.append(f"writing the result to {practice_system_name(clinic)} switched {'on' if write_back else 'off'}")
    if said:
        chosen.updated_at = _now()
        record_event(db, by=signer.actor, action="eligibility_settings_changed", category="settings",
                     summary="Changed the eligibility settings: " + "; ".join(said), clinic_id=clinic.id,
                     entity_type="clinic", entity_id=clinic.id)
    await _save(db)
    return await page(db, clinic, viewer=by)


# ------------------------------------------------------------------ which insurer a carrier is

async def insurers_page(db, clinic: RegisteredClinics) -> dict:
    """The insurers FumiSync has met in the clinic's dental system, and which of the
    clearinghouse's each is: those waiting for a person's choice first."""
    rows = (await db.scalars(select(ClinicInsurer).where(ClinicInsurer.clinic_id == clinic.id)
                             .execution_options(populate_existing=True))).all()
    rows = sorted(rows, key=lambda row: (row.state == insurer_rule.MATCHED, row.carrier_name.casefold()))
    return {"items": [_insurer_out(row) for row in rows]}


async def search_insurers(db, query: str) -> dict:
    """The clearinghouse's dental insurers nearest to a name or an id, for a person to choose from."""
    query = " ".join(query.split())
    if len(query) < SEARCH_FROM:
        return {"items": []}
    await db.commit()  # end the read: nothing waits on the clearinghouse inside a transaction
    return {"items": [_payer_out(payer) for payer in await _search(query)]}


async def listed_insurer(payer_ref: str, payer_id: str) -> Payer:
    """An insurer a person chose from a search, found again in the clearinghouse's list by the id
    the search showed (payer_id) and its reference there (payer_ref): its name and id are never
    taken from the browser. InvalidRequest when the list no longer holds it."""
    wanted, payer_id = payer_ref.strip(), payer_id.strip()
    payer = next((found for found in await _search(payer_id) if found.ref == wanted), None) if payer_id else None
    if payer is None:
        raise InvalidRequest(NOT_LISTED)
    return payer


async def choose_insurer(db, clinic: RegisteredClinics, insurer_id: UUID, *, by: Users, payer_ref: str,
                         payer_id: str = "", now: datetime | None = None) -> dict:
    """A person says which insurer one of the clinic's carriers is. The insurer is taken from what
    FumiSync offered for the carrier, or found again in the clearinghouse's list by the id the
    person's search showed: never from what the browser says its name or id is.

    Visits that could not be checked for want of this choice are checked now (as the person's
    checks): the answer says how many."""
    _must_be_on(clinic)
    signer, wanted = Signer.of(by), payer_ref.strip()
    row = await _insurer(db, clinic, insurer_id)
    payer = next((_payer(offer) for offer in row.offered or [] if offer.get("ref") == wanted), None)
    if payer is None:
        await db.commit()
        payer = await listed_insurer(wanted, payer_id)
    clinic = await _still_on(db, clinic)
    row = await _insurer(db, clinic, insurer_id)
    at = now or _now()
    insurers.chosen(row, payer, by=signer.user_id, now=at)
    record_event(db, by=signer.actor, action="insurer_chosen", category="settings",
                 summary=f'Chose {payer.name} for the insurer "{row.carrier_name}" in {practice_system_name(clinic)}',
                 target=row.carrier_name, clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
    asked = await _check_those_waiting(db, clinic, row, signer.user_id, at)
    await _save(db)
    if asked:
        await line_queue.ring_eligibility_checks()
    return {**_insurer_out(row), "visits_checked": asked}


async def _check_those_waiting(db, clinic: RegisteredClinics, row: ClinicInsurer, by: UUID, at: datetime) -> int:
    """Ask for the check of every coming visit whose last one ended "this insurer needs choosing"
    for this carrier. Never sent before, so never paid for: this is each visit's first question."""
    chosen = await checks.settings_for(db, clinic.id)
    if chosen is None or not chosen.enabled:
        return 0
    today = clinic_time.local_today(clinic.clinic_timezone, at=at).isoformat()
    newest: dict[UUID, tuple] = {}
    for visit_id, state, reason, name in await db.execute(
            select(EligibilityCheck.appointment_id, EligibilityCheck.state, EligibilityCheck.reason,
                   EligibilityCheck.insurer_name)
            .join(Appointments, Appointments.id == EligibilityCheck.appointment_id)
            .where(EligibilityCheck.clinic_id == clinic.id, EligibilityCheck.state != checks.DROPPED,
                   Appointments.status == SCHEDULED, Appointments.date >= today)
            .order_by(EligibilityCheck.created_at)):
        newest[visit_id] = (state, reason, name)
    carrier, asked = insurer_rule.same_name(row.carrier_name), 0
    for visit_id, (state, reason, name) in newest.items():
        if state != checks.DONE or reason != eligibility.INSURER_NOT_MATCHED \
                or insurer_rule.same_name(name or "") != carrier:
            continue
        try:
            await checks.ask(db, clinic, visit_id, by=by, now=at)
            asked += 1
        except ServiceError:
            continue  # the visit passed or was cancelled this moment: nothing to check
    return asked


# ------------------------------------------------------------------ shared

def _valid(npi: str) -> str:
    npi = (npi or "").strip()
    if not is_npi(npi):
        raise InvalidRequest(NOT_AN_NPI)
    return npi


def _must_be_available(clinic: RegisteredClinics) -> None:
    if not reads_insurance(practice_provider(clinic)):
        raise Conflict(f"FumiSync cannot read insurance from {practice_system_name(clinic)} yet, so eligibility "
                       "checks are not available for this clinic.")


async def _must_be_admin(db, clinic: RegisteredClinics, by: Users, what: str) -> None:
    role = await get_clinic_role(db, by.id, clinic.id)
    if role is None or role.role != RoleType.ADMIN:
        raise PermissionDenied(f"Only an admin of {clinic.clinic_name} can {what}.")


def _on_under(chosen: ClinicEligibility | None, npi: str) -> bool:
    """Whether eligibility is already on under this number: then switching on changes nothing.
    On under another number, it is refused: that is a change of NPI, with its own log line."""
    if chosen is None or not chosen.enabled:
        return False
    if chosen.npi != npi:
        raise Conflict(ALREADY_ON)
    return True


async def _on(db, clinic: RegisteredClinics) -> ClinicEligibility:
    chosen = await checks.settings_for(db, clinic.id)
    if chosen is None or not chosen.enabled:
        raise Conflict(checks.NOT_ON)
    return chosen


async def _allowed(db, clinic_id: UUID, npi: str) -> EligibilityPermission | None:
    """The clinic's permission for this number on the current terms, if it gave one."""
    return await db.scalar(select(EligibilityPermission).where(
        EligibilityPermission.clinic_id == clinic_id, EligibilityPermission.npi == npi,
        EligibilityPermission.terms_version == docs.ELIGIBILITY_TERMS_VERSION))


async def _permission(db, clinic_id: UUID, npi: str) -> EligibilityPermission | None:
    """The permission the clinic's checks run under: its newest for this number."""
    return await db.scalar(select(EligibilityPermission)
                           .where(EligibilityPermission.clinic_id == clinic_id, EligibilityPermission.npi == npi)
                           .order_by(EligibilityPermission.given_at.desc()).limit(1))


async def _to_allow(db, clinic: RegisteredClinics, npi: str, terms_version: str | None) -> Registered | str:
    """What the registry shows for a number the clinic has not allowed yet. For one it has, the
    name on that permission: nothing new is asked, and the registry is not read. Ends the read
    transaction before the registry is asked."""
    on_record = await _allowed(db, clinic.id, npi)
    if on_record is not None:
        return on_record.npi_name
    if not (terms_version or "").strip():
        raise Conflict(PERMISSION_NEEDED)
    if terms_version.strip() != docs.ELIGIBILITY_TERMS_VERSION:
        raise Conflict(TERMS_UPDATED)
    await db.commit()
    shown = await _ask_registry(npi)
    if shown is None:
        raise InvalidRequest(NO_SUCH_NPI)
    if not shown.active:
        raise InvalidRequest(DEACTIVATED)
    return shown


async def _allow(db, clinic: RegisteredClinics, npi: str, shown: Registered | str, signer: Signer, seen: Seen) -> str:
    """Keep the admin's permission for a number the clinic had not allowed, unless another admin
    gave it while the registry was being read. Returns the name the registry showed."""
    if isinstance(shown, str):
        return shown
    on_record = await _allowed(db, clinic.id, npi)
    if on_record is not None:
        return on_record.npi_name
    db.add(EligibilityPermission(
        id=uuid4(), clinic_id=clinic.id, clinic_name=clinic.clinic_name, npi=npi, npi_name=shown.name,
        npi_kind=shown.kind, npi_speciality=shown.speciality or None, npi_address=shown.address or None,
        terms_version=docs.ELIGIBILITY_TERMS_VERSION, user_id=signer.user_id, signer_name=signer.name or signer.email,
        signer_email=signer.email, signer_role=RoleType.ADMIN.value.capitalize(), ip_address=seen.ip_address,
        user_agent=seen.user_agent, given_at=_now()))
    return shown.name


async def _ask_registry(npi: str) -> Registered | None:
    try:
        return await npi_registry().find(npi, waiting=True)
    except CANNOT_ASK as trouble:
        logger.warning("The national NPI registry could not be asked", extra={"error_type": type(trouble).__name__})
        raise OperationFailed(REGISTRY_DOWN) from trouble


async def _search(query: str) -> list[Payer]:
    try:
        return await payer_directory().find_payers(query, waiting=True)
    except CANNOT_ASK as trouble:
        logger.warning("The clearinghouse's insurer list could not be searched",
                       extra={"error_type": type(trouble).__name__})
        raise OperationFailed(LIST_DOWN) from trouble


async def _insurer(db, clinic: RegisteredClinics, insurer_id: UUID) -> ClinicInsurer:
    row = await db.scalar(select(ClinicInsurer).where(ClinicInsurer.id == insurer_id,
                                                      ClinicInsurer.clinic_id == clinic.id)
                          .execution_options(populate_existing=True))
    if row is None:
        raise NotFound("This insurer was not found.")  # also for another clinic's
    return row


async def _save(db) -> None:
    try:
        await db.commit()
    except IntegrityError as clash:
        await db.rollback()
        raise Conflict(CHANGED_MEANWHILE) from clash


def _registered_out(permission: EligibilityPermission | None) -> dict | None:
    """What the national registry showed for the clinic's NPI when its admin allowed it."""
    if permission is None:
        return None
    return {"name": permission.npi_name, "kind": permission.npi_kind, "speciality": permission.npi_speciality,
            "address": permission.npi_address}


def _permission_out(permission: EligibilityPermission | None) -> dict | None:
    if permission is None:
        return None
    return {"given_by": permission.signer_name, "role": permission.signer_role, "given_at": permission.given_at,
            "npi": permission.npi, "npi_name": permission.npi_name, "terms_version": permission.terms_version}


def _insurer_out(row: ClinicInsurer) -> dict:
    matched = row.state == insurer_rule.MATCHED
    return {"id": row.id, "name": row.carrier_name, "electronic_id": row.carrier_payer_id or None, "state": row.state,
            "matched_by": row.matched_by if matched else None,
            "insurer": {"ref": row.payer_ref, "payer_id": row.payer_id, "name": row.payer_name,
                        "checks": row.payer_checks} if matched else None,
            "offered": [_payer_out(_payer(offer)) for offer in row.offered or []]}


def _payer(offer: dict) -> Payer:
    return Payer(ref=str(offer.get("ref") or ""), payer_id=str(offer.get("payer_id") or ""),
                 name=str(offer.get("name") or ""), checks=str(offer.get("checks") or insurer_rule.CHECKS_SUPPORTED))


def _payer_out(payer: Payer) -> dict:
    return {"ref": payer.ref, "payer_id": payer.payer_id, "name": payer.name, "checks": payer.checks}


def _now() -> datetime:
    return datetime.now(timezone.utc)
