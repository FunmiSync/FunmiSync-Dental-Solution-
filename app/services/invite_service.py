"""Issue and accept DSO/clinic membership invites."""
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import cast
from urllib.parse import urlencode
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.cache.team_member_cache import invalidate_clinic_team_members_cache, invalidate_dso_team_members_cache
from app.infrastructure import line_queue
from app.infrastructure.transaction_lock import hold_until_commit
from app.models.entities import Dso, MemberInvite, RegisteredClinics, RoleAssignment, RoleType, ScopeType, Users
from app.security.rbac import get_clinic_role
from app.services import account_emails
from app.services.audit_logs import Actor, person, person_by_id, record_event
from app.services.errors import Conflict, Gone, NotFound, OperationFailed, PermissionDenied

logger = logging.getLogger(__name__)

INVITE_TTL_HOURS = settings.invite_ttl_hours
ALREADY_A_MEMBER = "Already a member in this scope"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hash_token(raw_token: str) -> str:
    # Only the hash is stored, so a database leak does not expose usable tokens.
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# --------------------------------------------------------------- create

async def create_dso_invite(db: AsyncSession, *, dso_id: UUID, actor: RoleAssignment, email: str, role: str, created_by: UUID) -> dict:
    if actor.role == RoleType.MANAGER and role == "manager":
        logger.warning("Manager can only add staff", extra={"user": created_by, "role": actor.role})
        raise PermissionDenied("Manager can only invite staff")

    email = email.lower().strip()
    raw_token, invite = await _issue_invite(
        db,
        email=email,
        scope_type=ScopeType.DSO,
        scope_filter=MemberInvite.dso_id == dso_id,
        dso_id=dso_id,
        clinic_id=None,
        role=role,
        created_by=created_by,
        team=await db.scalar(select(Dso.name).where(Dso.id == dso_id)) or "your team",
        failure_detail="Failed o create Dso invite",
    )
    logger.info("DSO invite created", extra={"actor_user_id": created_by, "email": email, "dso_id": dso_id, "role": role})
    return {
        "message": "Dso invite created",
        "invite_token": raw_token,
        "expires_at": invite.expires_at.isoformat(),
    }


async def create_clinic_invite(db: AsyncSession, *, clinic: RegisteredClinics, email: str, role: str, created_by: UUID) -> dict:
    if role == "manager" and await _is_manager(db, user_id=created_by, clinic=clinic):
        raise PermissionDenied("Manger can only invite staff")

    email = email.lower().strip()
    raw_token, invite = await _issue_invite(
        db,
        email=email,
        scope_type=ScopeType.CLINIC,
        scope_filter=MemberInvite.clinic_id == clinic.id,
        dso_id=clinic.dso_id,  # keeps DSO context for clinics inside a DSO
        clinic_id=clinic.id,
        role=role,
        created_by=created_by,
        team=clinic.clinic_name,
        failure_detail="Failed to create clinic invite",
    )
    logger.info("Clinic invite created", extra={"actor_user_id": created_by, "email": email, "role": role})
    return {
        "message": "Clinic invite created",
        "invite_token": raw_token,  # also emailed to the person (services.account_emails)
        "expires_at": invite.expires_at.isoformat(),
    }


async def _is_manager(db: AsyncSession, *, user_id: UUID, clinic: RegisteredClinics) -> bool:
    # A clinic manager may invite staff only. The inviter's role in this clinic decides, and
    # nothing else (owner, 2026-11-25: the DSO runs the business, each clinic's team runs the
    # clinic). A DSO role gives no pass into a clinic (rbac.can_manage_clinic), so it limits no
    # one there either: a clinic admin who is also a DSO manager invites as the clinic's admin.
    clinic_role = await get_clinic_role(db, user_id, clinic.id)
    return clinic_role is not None and clinic_role.role == RoleType.MANAGER


async def _issue_invite(db: AsyncSession, *, email: str, scope_type: ScopeType, scope_filter, dso_id: UUID | None,
                  clinic_id: UUID | None, role: str, created_by: UUID, team: str,
                  failure_detail: str) -> tuple[str, MemberInvite]:
    now = _now()

    # Issuing a new invite cancels any earlier pending invite for the same person and scope.
    # Two issued at once would each find none to cancel and leave two valid invites, so they
    # take turns: the second waits for the first to save, then cancels it like any other.
    scope_id = clinic_id if scope_type == ScopeType.CLINIC else dso_id
    await hold_until_commit(db, f"invite:{scope_type.value}:{scope_id}:{email}")
    pending = (await db.scalars(select(MemberInvite).where(
        MemberInvite.email == email,
        MemberInvite.scope_type == scope_type,
        scope_filter,
        MemberInvite.accepted_at.is_(None),
        MemberInvite.revoked_at.is_(None),
    ))).all()
    for row in pending:
        row.revoked_at = now

    raw_token = secrets.token_urlsafe(48)
    invite = MemberInvite(
        email=email,
        token_hash=hash_token(raw_token),
        scope_type=scope_type,
        dso_id=dso_id,
        clinic_id=clinic_id,
        role=RoleType(role),
        created_by=created_by,
        expires_at=now + timedelta(hours=INVITE_TTL_HOURS),
    )

    by = await person_by_id(db, created_by)
    as_role = RoleType(role).value.title()
    try:
        db.add(invite)
        await db.flush()
        record_event(db, by=by, action="invite_resent" if pending else "invite_sent", category="team",
                     summary=(f"Sent a new invite to {email} as {as_role}; the earlier one no longer works" if pending
                              else f"Invited {email} as {as_role}"),
                     target=email, entity_type="invite", entity_id=invite.id, **_invite_log(invite))
        # The invite's email, saved with it; a newer invite to the same team replaces one still waiting.
        await account_emails.queue(
            db, to=email, kind="invite", expires_at=invite.expires_at,
            replace_key=f"invite:{scope_type.value}:{scope_id}",
            data={"inviter": by.name, "inviter_email": by.email, "team": team, "role": as_role, "email": email,
                  "expires_on": f"{invite.expires_at.day} {invite.expires_at:%B %Y}",
                  "link": f"{settings.frontend_base_url}/accept-invite?{urlencode({'token': raw_token, 'email': email})}"})
        await db.commit()
    except IntegrityError as exc:
        # The database allows one pending invite per person and scope (uq_pending_*_invite).
        # The lock above makes requests take turns, so this means one slipped past it.
        await db.rollback()
        logger.warning("Invite not created: another was issued for this person at the same moment",
                       extra={"user_id": created_by})
        raise Conflict("Another invite for this person was issued at the same moment; send it again "
                       "to replace that one") from exc
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception("Invite creation failed: database error", extra={"user_id": created_by})
        raise OperationFailed(failure_detail) from exc

    await line_queue.ring_account_emails()
    return raw_token, invite


# --------------------------------------------------------------- accept

async def accept_invite(db: AsyncSession, *, token: str, user: Users) -> dict:
    # Lock the invite row so two concurrent accepts cannot both create memberships.
    invite = await db.scalar(
        select(MemberInvite)
        .where(
            MemberInvite.token_hash == hash_token(token),
            MemberInvite.accepted_at.is_(None),
            MemberInvite.revoked_at.is_(None),
        )
        .with_for_update().execution_options(populate_existing=True).limit(1)
    )

    if invite is None:
        logger.warning("Invite accept rejected: invalid invite token", extra={"user_id": user.id})
        raise NotFound("Invalid invite token")

    # The time is read once the row is ours: the lookup may have waited for another request's
    # lock, and the invite may have expired meanwhile. The same time is its accepted_at.
    now = _now()
    if invite.expires_at is None or invite.expires_at <= now:
        raise Gone("Invite token expired")

    if invite.email.lower().strip() != user.email.lower().strip():
        logger.warning("Invite accept rejected: email mismatch",
                       extra={"user_id": user.id, "invite_id": invite.id, "scope_type": invite.scope_type.value})
        raise PermissionDenied("Invite email mismatch")

    # Plain values: a rollback below expires the rows this session loaded, the user's included.
    who, user_id, invite_id = person(user), user.id, invite.id
    if await _has_active_membership(db, user_id=user_id, invite=invite):
        invite.accepted_at = now
        _audit_accept(db, invite, who, already_member=True)
        await db.commit()
        return {"message": ALREADY_A_MEMBER}

    clinic_scope = invite.scope_type == ScopeType.CLINIC
    try:
        db.add(RoleAssignment(
            user_id=user_id,                # invited user
            scope_type=invite.scope_type,
            # A clinic role is the person and the clinic; its DSO is the clinic's, read from the
            # clinic and never copied here (a copy goes stale; registration writes none either).
            # A DSO role is the person and the DSO.
            dso_id=None if clinic_scope else invite.dso_id,
            clinic_id=invite.clinic_id if clinic_scope else None,
            role=invite.role,
            created_by=invite.created_by,   # inviter
            is_active=True,
        ))
        invite.accepted_at = now
        _audit_accept(db, invite, who)
        await db.commit()
    except IntegrityError as exc:
        # The database allows one active role per person per clinic (or DSO), and has the final
        # word: two requests at once can both find no role. Refused by that rule, the person is
        # a member, and is told so. Any other refusal still fails.
        await db.rollback()
        if not await _accepted_as_member(db, invite_id=invite_id, user_id=user_id, who=who, now=now):
            logger.exception("Invite accept failed: database error", extra={"user_id": user_id})
            raise OperationFailed("Failed to accept invite") from exc
        return {"message": ALREADY_A_MEMBER}
    except SQLAlchemyError as exc:
        # Roll back first: logging must not touch rows the failure left unusable, which would
        # raise again and hide this error.
        await db.rollback()
        logger.exception("Invite accept failed: database error", extra={"user_id": user_id})
        raise OperationFailed("Failed to accept invite") from exc

    await _invalidate_team_cache(invite)
    return {"message": "Invite accepted successfully"}


async def _has_active_membership(db: AsyncSession, *, user_id: UUID, invite: MemberInvite) -> bool:
    """Asks what the database's one-role rule asks (uq_active_clinic_membership,
    uq_active_dso_membership): this person, this clinic (or DSO), active. A clinic role's dso_id
    plays no part: registration leaves it empty, and invites accepted before 2026-12-07 filled it."""
    in_scope = (RoleAssignment.clinic_id == invite.clinic_id if invite.scope_type == ScopeType.CLINIC
                else RoleAssignment.dso_id == invite.dso_id)
    return await db.scalar(select(RoleAssignment.id).where(
        RoleAssignment.user_id == user_id,
        RoleAssignment.scope_type == invite.scope_type,
        in_scope,
        RoleAssignment.is_active.is_(True),
    ).limit(1)) is not None


async def _accepted_as_member(db: AsyncSession, *, invite_id: UUID, user_id: UUID, who: Actor, now: datetime) -> bool:
    """After the database refused a second role: True, with the invite accepted as "already a
    member", when the person is a member now; False when they are not (another rule refused)."""
    invite = await db.get(MemberInvite, invite_id, populate_existing=True, with_for_update=True)
    if invite is None or not await _has_active_membership(db, user_id=user_id, invite=invite):
        await db.rollback()
        return False
    if invite.accepted_at is None and invite.revoked_at is None:
        invite.accepted_at = now
        _audit_accept(db, invite, who, already_member=True)
    await db.commit()
    return True


def _audit_accept(db: AsyncSession, invite: MemberInvite, who: Actor, *, already_member: bool = False) -> None:
    as_role = invite.role.value.title()
    record_event(db, by=who, action="invite_accepted", category="team",
                 summary=(f"Accepted the invite as {as_role}; was already a member" if already_member
                          else f"Accepted the invite and joined as {as_role}"),
                 entity_type="invite", entity_id=invite.id, **_invite_log(invite))


def _invite_log(invite: MemberInvite) -> dict:
    """A clinic invite is in the clinic's log only (also a DSO clinic's); a DSO invite in the DSO's."""
    if invite.scope_type == ScopeType.CLINIC:
        return {"clinic_id": invite.clinic_id}
    return {"dso_id": invite.dso_id}


async def _invalidate_team_cache(invite: MemberInvite) -> None:
    if invite.scope_type == ScopeType.DSO and invite.dso_id is not None:
        await invalidate_dso_team_members_cache(dso_id=cast(UUID, invite.dso_id))
    if invite.scope_type == ScopeType.CLINIC and invite.clinic_id is not None:
        await invalidate_clinic_team_members_cache(clinic_id=cast(UUID, invite.clinic_id))
