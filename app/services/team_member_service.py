"""A DSO's or a clinic's team: who is on it, and changing a member's role or removing them.

The rules (owner, 2026-12-09), the same for a DSO's team and a clinic's:
- the admin (who set the team up) changes the role of a manager or a staff member, between
  those two; nobody else changes roles;
- the admin removes a manager or a staff member; a manager removes staff only, as a manager
  invites staff only;
- nobody changes or removes the admin, or changes or removes themselves: the team always keeps
  the one who runs it;
- each team on its own: removing someone from a DSO's team leaves them on its clinics' teams,
  and a DSO role manages no clinic's team (the DSO runs the business, each clinic's team the clinic).

Removing someone switches their role off. Every request reads the role again, so it ends their
access at their next click; the row stays, so being invited back starts a new one."""
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import cast
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.entities import RoleAssignment, RoleType, ScopeType, Users
from app.schemas.api import team_member_list_out, team_member_row_out
from app.infrastructure.cache.team_member_cache import (
    TEAM_MEMBERS_TTL_SECONDS, clinic_team_members_cache_key, clinic_team_members_scope, dso_team_members_cache_key,
    dso_team_members_scope,
)
from app.infrastructure.cache.versioned import cached, note_changed
from app.services.audit_logs import person, record_event
from app.services.errors import NotFound, OperationFailed, PermissionDenied



logger = logging.getLogger(__name__)



def to_member_row(*, assignment: RoleAssignment, user: Users)-> team_member_row_out:
    return team_member_row_out(
        user_id= user.id,
        email= cast(str, user.email),
        role= assignment.role.value,
        scope= assignment.scope_type.value,
        joined_at= cast(datetime, assignment.created_at)
    )


async def build_dso_team_members_cached(
        db: AsyncSession,
        *,
        dso_id: UUID
)-> team_member_list_out:
    async def build() -> dict:
        return (await _build_team_members(db, ScopeType.DSO, RoleAssignment.dso_id == dso_id)).model_dump(mode="json")
    return team_member_list_out(**await cached(dso_team_members_scope(dso_id=dso_id),
                                               dso_team_members_cache_key(dso_id=dso_id), TEAM_MEMBERS_TTL_SECONDS, build))


async def build_clinic_team_members_cached(
        db: AsyncSession,
        *,
        clinic_id: UUID,
) -> team_member_list_out:
    async def build() -> dict:
        return (await _build_team_members(db, ScopeType.CLINIC,
                                          RoleAssignment.clinic_id == clinic_id)).model_dump(mode="json")
    return team_member_list_out(**await cached(clinic_team_members_scope(clinic_id=clinic_id),
                                               clinic_team_members_cache_key(clinic_id=clinic_id),
                                               TEAM_MEMBERS_TTL_SECONDS, build))


async def _build_team_members(db: AsyncSession, scope_type: ScopeType, in_scope) -> team_member_list_out:
    """The active members of a DSO or clinic team, oldest first."""
    rows = (await db.execute(
        select(RoleAssignment, Users).join(Users, Users.id == RoleAssignment.user_id).where(
            Users.is_active.is_(True),
            RoleAssignment.is_active.is_(True),
            RoleAssignment.scope_type == scope_type,
            in_scope,
        ).order_by(RoleAssignment.created_at.asc())
    )).all()
    items = [to_member_row(assignment=assignment, user=user) for assignment, user in rows]
    return team_member_list_out(generated_at=datetime.now(timezone.utc), active_count=len(items), items=items)


# --------------------------------------------------------------- changing the team

@dataclass(frozen=True)
class Team:
    """A DSO's team (scope DSO, the DSO's id) or a clinic's (scope CLINIC, the clinic's id)."""
    scope_type: ScopeType
    id: UUID

    def has(self, *conditions):
        """SQL conditions: a role in this team."""
        in_team = (RoleAssignment.clinic_id == self.id if self.scope_type == ScopeType.CLINIC
                   else RoleAssignment.dso_id == self.id)
        return (RoleAssignment.scope_type == self.scope_type, in_team, *conditions)

    @property
    def log(self) -> dict:
        """Whose audit log records it: the clinic's own (also inside a DSO), or the DSO's."""
        return {"clinic_id": self.id} if self.scope_type == ScopeType.CLINIC else {"dso_id": self.id}

    @property
    def page(self) -> str:
        """The cache scope of its team page."""
        if self.scope_type == ScopeType.CLINIC:
            return clinic_team_members_scope(clinic_id=self.id)
        return dso_team_members_scope(dso_id=self.id)


def dso_team(dso_id: UUID) -> Team:
    return Team(ScopeType.DSO, dso_id)


def clinic_team(clinic_id: UUID) -> Team:
    return Team(ScopeType.CLINIC, clinic_id)


async def change_member_role(db: AsyncSession, team: Team, *, by: Users, user_id: UUID,
                             role: str) -> team_member_row_out:
    """The member's role becomes role (manager or staff). Asking for the role they have already
    changes nothing, so a request sent again after a timeout gets the same answer."""
    actor = await _role(db, team, by.id)
    if actor is None or actor.role != RoleType.ADMIN:
        raise PermissionDenied("Only the team's admin can change roles")
    if user_id == by.id:
        raise PermissionDenied("You cannot change your own role")
    member = await _role(db, team, user_id, lock=True)
    if member is None:
        raise NotFound("Not a member of this team")
    if member.role == RoleType.ADMIN:
        raise PermissionDenied("The admin's role cannot be changed")

    user = cast(Users, await db.get(Users, user_id))
    wanted = RoleType(role)
    if member.role == wanted:
        return to_member_row(assignment=member, user=user)  # the lock goes with the request's session
    was = member.role
    member.role = wanted
    record_event(db, by=person(by), action="member_role_changed", category="team",
                 summary=f"Changed {_named(user)} from {was.value.title()} to {wanted.value.title()}",
                 target=user.email, entity_type="role_assignment", entity_id=member.id, **team.log)
    await _save(db, team, "Failed to change the member's role")
    logger.info("Team member's role changed", extra={"actor_user_id": by.id, "user_id": user_id,
                                                     "scope": team.scope_type.value, "role": wanted.value})
    return to_member_row(assignment=member, user=user)


async def remove_member(db: AsyncSession, team: Team, *, by: Users, user_id: UUID) -> None:
    """The member's role in this team is switched off. A member removed already is left as they
    are, so a request sent again after a timeout succeeds again instead of saying "not a member"."""
    actor = await _role(db, team, by.id)
    if actor is None or actor.role not in (RoleType.ADMIN, RoleType.MANAGER):
        raise PermissionDenied("Only the team's admin and managers can remove members")
    if user_id == by.id:
        raise PermissionDenied("You cannot remove yourself")
    member = await _role(db, team, user_id, lock=True)
    if member is None:
        removed_before = await db.scalar(select(RoleAssignment.id).where(
            RoleAssignment.user_id == user_id, *team.has(RoleAssignment.is_active.is_(False))).limit(1))
        if removed_before is None:
            raise NotFound("Not a member of this team")
        return
    if member.role == RoleType.ADMIN:
        raise PermissionDenied("The admin cannot be removed")
    # Read under the lock: an admin who made this person a manager a moment ago has the last word.
    if actor.role == RoleType.MANAGER and member.role != RoleType.STAFF:
        raise PermissionDenied("A manager can only remove staff")

    user = cast(Users, await db.get(Users, user_id))
    member.is_active = False
    record_event(db, by=person(by), action="member_removed", category="team",
                 summary=f"Removed {_named(user)}, who was {member.role.value.title()}",
                 target=user.email, entity_type="role_assignment", entity_id=member.id, **team.log)
    await _save(db, team, "Failed to remove the member")
    logger.info("Team member removed", extra={"actor_user_id": by.id, "user_id": user_id,
                                              "scope": team.scope_type.value})


async def _role(db: AsyncSession, team: Team, user_id: UUID, *, lock: bool = False) -> RoleAssignment | None:
    """The person's active role in the team. Locked: another change to it waits for this one to be
    saved, then reads what it saved (populate_existing), not what it read before waiting."""
    query = select(RoleAssignment).where(RoleAssignment.user_id == user_id,
                                         *team.has(RoleAssignment.is_active.is_(True))).limit(1)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


def _named(user: Users) -> str:
    return f"{user.full_name} ({user.email})" if user.full_name else cast(str, user.email)


async def _save(db: AsyncSession, team: Team, failure: str) -> None:
    note_changed(db, team.page)  # the team page is rebuilt once this is saved
    try:
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception(failure)
        raise OperationFailed(failure) from exc
