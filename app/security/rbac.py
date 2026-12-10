from fastapi import status, HTTPException
from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.entities import RoleAssignment, ScopeType, RoleType, RegisteredClinics
import logging
from uuid import UUID

logger = logging.getLogger(__name__)


async def get_dso_role(db: AsyncSession, user_id: UUID, dso_id: UUID):
    return await db.scalar(select(RoleAssignment).where(
        RoleAssignment.user_id == user_id,
        RoleAssignment.scope_type == ScopeType.DSO,
        RoleAssignment.dso_id == dso_id,
        RoleAssignment.is_active.is_(True),
    ).limit(1))


async def get_clinic_role(db: AsyncSession, user_id: UUID, clinic_id: UUID):
    return await db.scalar(select(RoleAssignment).where(
        RoleAssignment.user_id == user_id,
        RoleAssignment.scope_type == ScopeType.CLINIC,
        RoleAssignment.clinic_id == clinic_id,
        RoleAssignment.is_active.is_(True),
    ).limit(1))


async def _get_clinic(db: AsyncSession, clinic_id: UUID) -> RegisteredClinics:
    clinic = await db.scalar(select(RegisteredClinics).where(RegisteredClinics.id == clinic_id).limit(1))
    if not clinic:
        logger.warning("Clinic Not Found", extra={"Clinic": clinic_id})
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic Not Found")
    return clinic


async def require_dso_access(db: AsyncSession, user_id: UUID, dso_id: UUID):
    role = await get_dso_role(db, user_id, dso_id)
    if not role:
        logger.warning("No access to this DSO", extra={
            "dso": dso_id,
            "user": user_id
        })
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="No access to this DSO")
    return role


async def require_dso_manage(db: AsyncSession, user_id: UUID, dso_id: UUID):
    role = await require_dso_access(db, user_id, dso_id)
    if role.role not in {RoleType.ADMIN, RoleType.MANAGER}:
        logger.warning("Unauthorized access", extra={
            "dso": dso_id,
            "user": user_id
        })
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Not allowed for this DSO")
    return role


def on_clinic_team(user_id):
    """SQL condition: the user is on the team of the clinic in the query (RegisteredClinics) now.

    The one definition of a clinic's team, used to open its pages, to send its alerts and to
    show them in the bell: everyone with an active role in the clinic, plus the owner of a
    stand-alone clinic (who registered it). A DSO clinic's owner is the DSO's owner, and
    neither that nor a DSO role counts here: the DSO runs the business (money, new clinics,
    switching clinics off, the overview), each clinic's team runs that clinic. user_id is a
    value or a column (Users.id)."""
    has_role = exists().where(
        RoleAssignment.user_id == user_id,
        RoleAssignment.scope_type == ScopeType.CLINIC,
        RoleAssignment.clinic_id == RegisteredClinics.id,
        RoleAssignment.is_active.is_(True),
    )
    owns_standalone = and_(RegisteredClinics.dso_id.is_(None), RegisteredClinics.owner_id == user_id)
    return or_(has_role, owns_standalone)


def on_dso_team(user_id, dso_id):
    """SQL condition: the user is on the DSO's team now, an active DSO role (its owner holds
    the admin one). dso_id is a value or a column, e.g. UserNotification.dso_id."""
    return exists().where(
        RoleAssignment.user_id == user_id,
        RoleAssignment.scope_type == ScopeType.DSO,
        RoleAssignment.dso_id == dso_id,
        RoleAssignment.is_active.is_(True),
    )


async def require_clinic_access(db: AsyncSession, user_id: UUID, clinic_id: UUID):
    clinic = await _get_clinic(db, clinic_id)

    on_team = await db.scalar(select(RegisteredClinics.id).where(
        RegisteredClinics.id == clinic_id, on_clinic_team(user_id)))
    if on_team is not None:
        return clinic

    logger.warning("No access to this clinic", extra={
        "Clinic": clinic_id,
        "user": user_id
    })
    raise HTTPException(status.HTTP_403_FORBIDDEN, detail="No access to this clinic")


async def can_manage_clinic(db: AsyncSession, user_id: UUID, clinic_id: UUID) -> bool:
    # Only the clinic's own admins and managers, also inside a DSO: owning the DSO or a DSO
    # role gives no pass (see on_clinic_team). A stand-alone owner manages as the admin
    # registration made them.
    clinic_role = await get_clinic_role(db, user_id, clinic_id)
    return bool(clinic_role and clinic_role.role in {RoleType.ADMIN, RoleType.MANAGER})


async def require_clinic_manage(db: AsyncSession, user_id: UUID, clinic_id: UUID):
    clinic = await _get_clinic(db, clinic_id)

    if await can_manage_clinic(db, user_id, clinic_id):
        return clinic

    logger.warning("No manage permission for clinic", extra={
        "Clinic": clinic_id,
        "user": user_id
    })
    raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Not allowed for this clinic")
