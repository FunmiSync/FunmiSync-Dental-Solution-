"""Create users, DSOs and clinics, each with its owner membership, atomically."""
import logging
import secrets
from typing import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.infrastructure.cache.dashboard_cache import invalidate_dashboards
from app.infrastructure.cache.dso_clinic_page_cache import invalidate_dso_clinic_list_cache
from app.config import settings
from app.infrastructure import line_queue
from app.integrations.crm.registry import crm_adapter_for, crm_name
from app.domain.dental_systems import is_installed
from app.integrations.practice.registry import practice_provider, practice_system_name, sends_changes, system_name
from app.models.entities import (
    Dso, DsoPracticeFeed, PracticeInstall, RegisteredClinics, RoleAssignment, RoleType, ScopeType, Users,
)
from app.domain.agreements import CLINIC_BUSINESS, DSO_BUSINESS
from app.schemas.api import agreement_in, baa_signature_in, chair_map_value, cliniccreate, full_name_value
from app.security.oauth2 import hashpassword
from app.services.audit_logs import Actor, person_by_id, record_event
from app.services import account_emails, crm_clock, first_load, installed_settings, signup
from app.services.agreements import NOT_SEEN, Business, Seen, Signer, add_baa, add_personal
from app.services.clinic_connections import PRACTICE, new_connections
from app.services.clinic_time import same_clock
from app.services.errors import InvalidRequest, NotFound, OperationFailed

logger = logging.getLogger(__name__)


class RegistrationConflict(InvalidRequest):
    """The account, DSO or clinic being registered already exists (HTTP 400)."""


# ---------------------------------------------------------------- users
# Signing up with an email and password: services.signup (no code, no account).

async def create_google_user(db: AsyncSession, *, full_name: str | None, google_user: dict,
                             agreements: Sequence[agreement_in] = (), seen: Seen = NOT_SEEN) -> Users:
    """Google has checked the email is this person's, so the account is created at once. The name
    is the one typed, or else Google's; a sign-up waiting for a code for this email is dropped.
    agreements: the Terms of Service and Privacy Policy ticked on the sign-up form, saved with it."""
    try:
        full_name = full_name or full_name_value(google_user.get("name") or "")
    except ValueError as exc:
        raise InvalidRequest("Enter your full name to sign up with Google.") from exc
    if await db.scalar(select(Users.id).where(Users.google_sub == google_user["sub"]).limit(1)):
        logger.warning("Google registration rejected: Google account already exists", extra={"email": google_user["email"]})
        raise RegistrationConflict("Google account already registered. Use login with Google.")

    if await db.scalar(select(Users.id).where(Users.email == google_user["email"]).limit(1)):
        logger.warning("Google registration rejected: email already exists", extra={"email": google_user["email"]})
        raise RegistrationConflict("Email already exists. Sign in normally ")

    user = Users(
        full_name=full_name,
        email=google_user["email"],
        # Google users sign in with Google only; this password can never be typed.
        password=await run_in_threadpool(hashpassword, secrets.token_urlsafe(48)),
        google_sub=google_user["sub"],
        auth_provider="google",
    )
    try:
        await signup.forget_pending(db, email=google_user["email"])
        db.add(user)
        await db.flush()
        await add_personal(db, signer=Signer(user_id=user.id, name=user.full_name, email=user.email),
                           documents=agreements, seen=seen)
        await db.commit()
        await db.refresh(user)
    except IntegrityError as exc:
        await db.rollback()
        raise RegistrationConflict("Email already exists. Sign in normally ") from exc
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception("Google user registration failed during database write", extra={"email": google_user["email"]})
        raise OperationFailed("Failed to register user") from exc

    logger.info("Google user registered successfully", extra={"user_id": str(user.id), "email": user.email})
    return user


# ----------------------------------------------------------------- DSOs

async def create_dso(db: AsyncSession, *, user_id: UUID, name: str, shares_practice_database: bool = False,
                     emr_type: str | None = None, computer_name: str | None = None,
                     baa: baa_signature_in | None = None, seen: Seen = NOT_SEEN) -> Dso:
    """shares_practice_database: the DSO's clinics share one dental-system database, of emr_type
    (owner, 2026-12-08). Its one sending (dso_practice_feeds) is created with it; computer_name
    may also be typed later, on the DSO's settings. Nothing is sent before a clinic's first load.
    baa: its Business Associate Agreement, signed by its creator for it and all its clinics (owner,
    2026-12-15). Not signed here (none sent, or older words): its admins are asked in the app."""
    if shares_practice_database and not sends_changes(emr_type or ""):
        raise InvalidRequest(f"FumiSync cannot be sent the changes of {emr_type!r} yet. Choose another dental "
                             "system, or register the DSO's clinics as not sharing one database.")
    try:
        return await _insert_dso(db, user_id=user_id, name=name,
                                 shared=(emr_type, computer_name) if shares_practice_database else None,
                                 baa=baa, seen=seen)
    except SQLAlchemyError as exc:
        logger.error("DSO registration failed (%s)", type(exc).__name__)
        raise OperationFailed("Unable to register DSO") from exc


async def _insert_dso(db: AsyncSession, *, user_id: UUID, name: str,
                      shared: tuple[str, str | None] | None = None, baa: baa_signature_in | None = None,
                      seen: Seen = NOT_SEEN) -> Dso:
    if await db.scalar(select(Dso.id).where(Dso.user_id == user_id).limit(1)):
        raise RegistrationConflict("This Dso already exist")
    try:
        dso = Dso(name=name, user_id=user_id, shares_practice_database=shared is not None)
        db.add(dso)
        await db.flush()
        db.add(RoleAssignment(user_id=user_id, scope_type=ScopeType.DSO, dso_id=dso.id,
                              role=RoleType.ADMIN, created_by=user_id))
        summary = f"Created the DSO {name}"
        if shared is not None:
            provider, computer = shared
            db.add(DsoPracticeFeed(dso_id=dso.id, provider=provider, computer_name=computer))
            summary += f", whose clinics share one {system_name(provider)} database"
        creator = await person_by_id(db, user_id)
        record_event(db, by=creator, action="dso_created", category="organization",
                     summary=summary, target=name, dso_id=dso.id, entity_type="dso", entity_id=dso.id)
        if baa is not None:
            add_baa(db, signer=Signer(user_id=user_id, name=creator.name, email=creator.email or ""),
                    business=Business(DSO_BUSINESS, dso.id, name), signature=baa, seen=seen)
        await db.commit()
        await db.refresh(dso)
        return dso
    except IntegrityError as exc:
        await db.rollback()
        raise RegistrationConflict("This Dso already exist") from exc
    except Exception:
        await db.rollback()
        raise


async def get_dso(db: AsyncSession, *, dso_id: UUID) -> Dso:
    dso = await db.scalar(select(Dso).where(Dso.id == dso_id).limit(1))
    if not dso:
        raise NotFound("Dso Not Found")
    return dso


# -------------------------------------------------------------- clinics

async def register_standalone_clinic(db: AsyncSession, *, payload: cliniccreate, owner_id: UUID, request_id: str | None = None,
                                     seen: Seen = NOT_SEEN) -> RegisteredClinics:
    """payload.baa: the clinic's Business Associate Agreement, signed by whoever registers it (owner,
    2026-12-15). Not signed here (none sent, or older words): its admins are asked in the app."""
    await check_timezone_matches_crm(payload, request_id=request_id)
    same_clinic = select(RegisteredClinics.id).where(
        RegisteredClinics.owner_id == owner_id,
        RegisteredClinics.clinic_name == payload.clinic_name,
        RegisteredClinics.dso_id.is_(None),
    ).limit(1)
    duplicate = "You Already have a clinic created already"
    if await db.scalar(same_clinic):
        logger.warning("Duplicate clinic creation attempt",
                       extra={"user_id": owner_id, "clinic_name": payload.clinic_name, "request_id": request_id})
        raise RegistrationConflict(duplicate)

    clinic = await _save_clinic_with_admin(
        db,
        _new_clinic(payload, owner_id=owner_id, registered_by=owner_id),
        admin_user_id=owner_id,
        same_clinic=same_clinic, duplicate=duplicate,
        log_extra={"user_id": owner_id, "request_id": request_id, "clinic_name": payload.clinic_name},
        baa=payload.baa, seen=seen, install=_new_install(payload),
    )
    logger.info("Standalone clinic created",
                extra={"user_id": owner_id, "clinic_name": clinic.clinic_name, "owner_id": owner_id})
    return clinic


async def register_dso_clinic(db: AsyncSession, *, dso: Dso, payload: cliniccreate, actor_user_id: UUID, request_id: str | None = None) -> RegisteredClinics:
    await check_timezone_matches_crm(payload, request_id=request_id)
    await _fits_shared_database(db, dso_id=dso.id, payload=payload)
    same_clinic = select(RegisteredClinics.id).where(
        RegisteredClinics.dso_id == dso.id,
        RegisteredClinics.clinic_number == payload.clinic_number,
    ).limit(1)
    duplicate = "Clinic already exist in DSO"
    if await db.scalar(same_clinic):
        raise RegistrationConflict(duplicate)

    # The DSO owner owns the clinic; the person who created it becomes its admin.
    clinic = await _save_clinic_with_admin(
        db,
        _new_clinic(payload, owner_id=dso.user_id, registered_by=actor_user_id, dso_id=dso.id),
        admin_user_id=actor_user_id,
        same_clinic=same_clinic, duplicate=duplicate,
        log_extra={"user_id": actor_user_id, "request_id": request_id, "clinic_name": payload.clinic_name, "dso_id": dso.id},
        install=_new_install(payload),
    )
    await invalidate_dso_clinic_list_cache(dso_id=dso.id)
    await invalidate_dashboards(dso_id=dso.id)  # a new row on the group's Overview
    logger.info("DSO clinic created",
                extra={"user_id": actor_user_id, "clinic_name": clinic.clinic_name, "dso_id": dso.id, "owner_id": dso.user_id})
    return clinic


async def _fits_shared_database(db: AsyncSession, *, dso_id: UUID, payload: cliniccreate) -> None:
    """A clinic of a DSO sharing one dental-system database (shared_practice_changes) is on that
    system, and has its number there: each change the database sends names its clinic by it.
    Its computer is the DSO's. The DSO is read locked until the clinic is saved, so its owner
    cannot switch the sharing on meanwhile with this clinic left unchecked."""
    dso = await db.scalar(select(Dso).where(Dso.id == dso_id).with_for_update()
                          .execution_options(populate_existing=True))
    if dso is None or not dso.shares_practice_database:
        return
    feed = await db.scalar(select(DsoPracticeFeed).where(DsoPracticeFeed.dso_id == dso_id).limit(1))
    if feed is None:
        return
    system = system_name(feed.provider)
    if payload.emr_type.strip().lower() != feed.provider:
        raise InvalidRequest(f"This DSO's clinics share one {system} database: register the clinic with {system}.")
    if payload.clinic_number < 1:
        raise InvalidRequest(f"Enter the clinic's number in {system}: each change {system} sends names its clinic "
                             "by that number.")
    if payload.computer_name:
        raise InvalidRequest(f"This DSO's clinics share one {system} database: the computer that sends its changes "
                             "is set on the DSO's settings, not for each clinic.")


async def check_timezone_matches_crm(payload: cliniccreate, *, request_id: str | None = None) -> None:
    """Refuse a clinic timezone that disagrees with the CRM account's own.

    The CRM sends appointment times on its account's clock and we read them on the clinic's
    (booking_rules.appointment_window), so a mismatch books every appointment hours off.
    The person registering can correct it now, on the form. The clinic's line asks again
    before it sends anything (clinic_line), should the CRM's timezone be changed later.

    Runs before any database query, so no transaction waits on the CRM. If the CRM cannot
    say (slow, down, keys refused, no timezone in its reply), the clinic is registered and
    the unchecked timezone is logged: an optional check must not block registration.
    """
    adapter = crm_adapter_for(payload.crm_type)
    if adapter is None:
        return
    log_extra = {"crm": adapter.name, "clinic_timezone": payload.clinic_timezone, "request_id": request_id}
    crm_timezone = await crm_clock.crm_timezone(adapter, api_key=payload.crm_api_key,
                                                account_ref=payload.location_id, log_extra=log_extra)
    if crm_timezone is None:
        return  # the CRM could not say; logged
    if not same_clock(crm_timezone, payload.clinic_timezone):
        logger.warning("Clinic registration refused: timezone differs from the CRM's",
                       extra={**log_extra, "crm_timezone": crm_timezone})
        crm = adapter.display_name
        raise InvalidRequest(
            f"{crm} keeps this location's appointment times in {crm_timezone}, but the clinic's timezone "
            f"was entered as {payload.clinic_timezone}, so appointments would be booked at the wrong time. "
            f"Choose {crm_timezone}, or correct the location's timezone in {crm} first.")


def _new_install(payload: cliniccreate) -> PracticeInstall | None:
    """A dental system reached through a program on the clinic's server: how its install starts,
    saved with the clinic. None for the others."""
    if not is_installed(payload.emr_type):
        return None
    return PracticeInstall(installer=payload.installer, it_name=payload.it_name,
                           it_email=str(payload.it_email) if payload.it_email else None, it_phone=payload.it_phone)


def _new_clinic(payload: cliniccreate, *, owner_id: UUID, registered_by: UUID,
                dso_id: UUID | None = None) -> RegisteredClinics:
    # Provider credentials and the webhook secret are stored encrypted only, on the clinic's
    # two connections (clinic_connections). Whoever registers it is who last set its keys.
    # The computer that sends its dental system's changes, if typed: used once its first load
    # is finished (practice_changes).
    clinic = RegisteredClinics(
        crm_type=payload.crm_type,
        clinic_name=payload.clinic_name,
        clinic_number=payload.clinic_number,
        clinic_timezone=payload.clinic_timezone,
        operatory_calendar_map=chair_map_value(payload.operatory_calendar_map),
        owner_id=owner_id,
        dso_id=dso_id,
        integrations=new_connections(
            crm_type=payload.crm_type, emr_type=payload.emr_type,
            developer_key=None if is_installed(payload.emr_type) else payload.od_developer_key,
            customer_key=None if is_installed(payload.emr_type) else payload.od_customer_key,
            crm_api_key=payload.crm_api_key, location_id=payload.location_id, calendar_id=payload.calendar_id,
            by=registered_by),
    )
    clinic.connection(PRACTICE).computer_name = payload.computer_name
    return clinic


async def _save_clinic_with_admin(db: AsyncSession, clinic: RegisteredClinics, *, admin_user_id: UUID,
                                  same_clinic, duplicate: str, log_extra: dict,
                                  baa: baa_signature_in | None = None, seen: Seen = NOT_SEEN,
                                  install: PracticeInstall | None = None) -> RegisteredClinics:
    """Insert the clinic and its admin role together. same_clinic: the query the caller checked
    before inserting. If another request saved that clinic in between, the database's unique
    rule refuses this insert; the answer is then the caller's usual duplicate message. baa: a
    standalone clinic's Business Associate Agreement, signed with it, before its first load."""
    try:
        db.add(clinic)
        await db.flush()
        db.add(RoleAssignment(
            user_id=admin_user_id,
            scope_type=ScopeType.CLINIC,
            clinic_id=clinic.id,
            role=RoleType.ADMIN,
            created_by=admin_user_id,
            is_active=True,
        ))
        # In the clinic's log, and in its DSO's: the DSO's log shows who created its clinics.
        admin = await person_by_id(db, admin_user_id)
        record_event(db, by=admin, action="clinic_created", category="organization",
                     summary=f"{'Created' if clinic.dso_id else 'Registered'} the clinic {clinic.clinic_name}",
                     target=clinic.clinic_name, clinic_id=clinic.id, dso_id=clinic.dso_id, entity_type="clinic",
                     entity_id=clinic.id)
        if baa is not None and clinic.dso_id is None:
            add_baa(db, signer=Signer(user_id=admin_user_id, name=admin.name, email=admin.email or ""),
                    business=Business(CLINIC_BUSINESS, clinic.id, clinic.clinic_name), signature=baa, seen=seen)
        await _email_clinic_registered(db, clinic, admin)
        # Its start, saved with it: the worker tests its keys first, then copies its coming
        # appointments (services.first_load). Registration never waits on either system for it.
        # A dental system installed on the clinic's server starts once its chairs are matched
        # (installed_settings): until FumiSync's team links it, there is nothing to test.
        if install is None:
            first_load.start(db, clinic)
        else:
            install.clinic_id = clinic.id
            db.add(install)
        await db.commit()
        await db.refresh(clinic)
    except IntegrityError as exc:
        await db.rollback()
        if await db.scalar(same_clinic):
            logger.warning("Duplicate clinic creation attempt (registered at the same moment)", extra=log_extra)
            raise RegistrationConflict(duplicate) from exc
        logger.exception("Database error while creating clinic", extra=log_extra)
        raise OperationFailed("Unable to create clinic at this time") from exc
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception("Database error while creating clinic", extra=log_extra)
        raise OperationFailed("Unable to create clinic at this time") from exc
    await line_queue.ring_account_emails()
    if install is None:
        await line_queue.ring_first_load(clinic.id)
    else:  # our team gets its server an install key (never fails the registration)
        await installed_settings.new_install(db, clinic, install)
    return clinic


async def _email_clinic_registered(db: AsyncSession, clinic: RegisteredClinics, admin: Actor) -> None:
    """The "clinic is registered" email, saved with the clinic: to who registered it, and to the
    DSO's owner when it is a DSO's clinic and someone else registered it."""
    owner = await person_by_id(db, clinic.owner_id) if clinic.owner_id != admin.user_id else admin
    recipients = {person.email: person for person in (admin, owner) if person.email}
    details = {"clinic": clinic.clinic_name, "practice_system": practice_system_name(clinic),
               "crm": crm_name(clinic.crm_type), "link": f"{settings.frontend_base_url}/clinic/{clinic.id}/settings",
               "installed": is_installed(practice_provider(clinic))}
    for email, person in recipients.items():
        await account_emails.queue(db, to=email, kind="clinic_registered", data={"name": person.name, **details})
