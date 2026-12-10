"""Telling people about a clinic: when a DSO switches one of its clinics off, or back on (owner,
2026-12-09; switching on tells the same people, with what happens to its appointments).

- The DSO's owner (who created it, its only admin) gets an email.
- Everyone on the DSO's team (owner, managers, staff) gets a notice in the bell, with the same
  words, and where the DSO's shared sending goes when it used the clinic's keys.
- Everyone on the clinic's own team gets a notice: "Your DSO (Tola Adeyemi) switched off ...".
  Someone on both teams gets the DSO's one only.

All of it is added to the caller's transaction, so it is saved with the switch-off, or not at
all. The caller commits, then rings the email worker (line_queue.ring_account_emails): the API
never sends an email. Who did it is named as they were at the time, as in the audit logs.
"""
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select

from app.config import settings
from app.models.entities import Dso, RegisteredClinics, UserNotification, Users
from app.security.rbac import on_dso_team
from app.integrations.crm.registry import crm_name
from app.services import account_emails
from app.services.audit_logs import Actor
from app.services.clinic_switch_on import STARTING_AGAIN, SwitchedOn
from app.services.clinic_time import zone
from app.services.sync_alerts import clinic_team

SWITCHED_OFF = "clinic_switched_off"
SWITCHED_ON = "clinic_switched_on"
STOPPED = "Its appointments have stopped syncing."


async def dso_team(db, dso_id: UUID) -> list[Users]:
    """Everyone on the DSO's team now (rbac.on_dso_team); active users only, each once."""
    return list((await db.scalars(
        select(Users).where(Users.is_active.is_(True), on_dso_team(Users.id, dso_id)).order_by(Users.id))).all())


async def clinic_switched_off(db, clinic: RegisteredClinics, *, by: Actor, at: datetime,
                              sending: str | None) -> None:
    """The DSO switched the clinic off: the notices and the owner's email. sending: what the DSO
    is told about its shared sending (shared_practice_changes.sending_after_switch_off)."""
    words = " ".join(filter(None, (f"{by.name} switched off {clinic.clinic_name}. {STOPPED}", sending)))
    told = set()
    for user in await dso_team(db, clinic.dso_id):
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=SWITCHED_OFF, clinic_id=clinic.id,
                                dso_id=clinic.dso_id, message=words))
        told.add(user.id)
    for user in await clinic_team(db, clinic):
        if user.id not in told:
            db.add(UserNotification(id=uuid4(), user_id=user.id, kind=SWITCHED_OFF, clinic_id=clinic.id,
                                    message=f"Your DSO ({by.name}) switched off {clinic.clinic_name}. {STOPPED}"))
    await _email_owner(db, clinic, by=by, at=at, sending=sending)


async def _email_owner(db, clinic: RegisteredClinics, *, by: Actor, at: datetime, sending: str | None) -> None:
    owner = await _owner(db, clinic)
    if owner is None:
        return
    await account_emails.queue(db, to=owner.email, kind=SWITCHED_OFF, data={
        "name": owner.full_name, "who": None if by.user_id == owner.id else by.name, "who_email": by.email,
        "clinic": clinic.clinic_name, "sending": sending, "link": settings.frontend_base_url,
        "when": _when(clinic, at)})


def what_happens(clinic: RegisteredClinics, switched_on: SwitchedOn) -> tuple[str, str]:
    """What happens to a clinic switched back on: its appointments, then what the CRM sent while
    it was off (its webhook turned that away)."""
    if switched_on.how == STARTING_AGAIN:
        now = (f"{switched_on.why}, so it starts again like a new clinic: its keys are tested, then its "
               "appointments of the next 60 days are copied.")
    else:
        now = "Its appointments are syncing again, starting with the changes made while it was off."
    crm = crm_name(clinic.crm_type)
    return now, f"Anything booked or changed in {crm} while it was off was not received: save it again in {crm} to sync it."


async def clinic_switched_on(db, clinic: RegisteredClinics, *, by: Actor, at: datetime,
                             switched_on: SwitchedOn) -> None:
    """The DSO switched the clinic back on: the same people as when it was switched off are told,
    with what happens to its appointments."""
    happens, crm_note = what_happens(clinic, switched_on)
    told = set()
    for user in await dso_team(db, clinic.dso_id):
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=SWITCHED_ON, clinic_id=clinic.id,
                                dso_id=clinic.dso_id,
                                message=f"{by.name} switched {clinic.clinic_name} back on. {happens} {crm_note}"))
        told.add(user.id)
    for user in await clinic_team(db, clinic):
        if user.id not in told:
            db.add(UserNotification(id=uuid4(), user_id=user.id, kind=SWITCHED_ON, clinic_id=clinic.id,
                                    message=f"Your DSO ({by.name}) switched {clinic.clinic_name} back on. "
                                            f"{happens} {crm_note}"))
    owner = await _owner(db, clinic)
    if owner is not None:
        await account_emails.queue(db, to=owner.email, kind=SWITCHED_ON, data={
            "name": owner.full_name, "who": None if by.user_id == owner.id else by.name, "who_email": by.email,
            "clinic": clinic.clinic_name, "happens": happens, "crm_note": crm_note,
            "link": settings.frontend_base_url, "when": _when(clinic, at)})


async def _owner(db, clinic: RegisteredClinics) -> Users | None:
    """The DSO's owner, when they can be emailed."""
    owner = await db.scalar(select(Users).join(Dso, Dso.user_id == Users.id).where(Dso.id == clinic.dso_id))
    return owner if owner is not None and owner.is_active and owner.email else None


def _when(clinic: RegisteredClinics, at: datetime) -> str:
    """The moment in the clinic's own time, as emails show it."""
    local = at.astimezone(zone(clinic.clinic_timezone))
    return f"{local.day} {local:%B %Y} at {local:%H:%M} ({clinic.clinic_timezone or 'UTC'})"
