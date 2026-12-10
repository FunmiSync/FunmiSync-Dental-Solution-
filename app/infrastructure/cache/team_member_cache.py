"""Keys and scopes of the team pages' cache (entries live in app.infrastructure.cache.versioned).

Versioned (Codex review #5, 2026-12-09): a page built before a member joined or left is saved
under the old version, where nobody looks, instead of being put back over the new one for five
minutes."""
from uuid import UUID

from app.infrastructure.cache.versioned import invalidate

TEAM_MEMBERS_TTL_SECONDS = 300


def dso_team_members_scope(*, dso_id: UUID) -> str:
    return f"team_members:dso:{dso_id}"


def clinic_team_members_scope(*, clinic_id: UUID) -> str:
    return f"team_members:clinic:{clinic_id}"


def dso_team_members_cache_key(*, dso_id: UUID) -> str:
    return f"team_members:dso:{dso_id}:page"


def clinic_team_members_cache_key(*, clinic_id: UUID) -> str:
    return f"team_members:clinic:{clinic_id}:page"


async def invalidate_dso_team_members_cache(*, dso_id: UUID) -> None:
    await invalidate(dso_team_members_scope(dso_id=dso_id))


async def invalidate_clinic_team_members_cache(*, clinic_id: UUID) -> None:
    await invalidate(clinic_team_members_scope(clinic_id=clinic_id))
