"""Keys and scope of the DSO clinic list cache (entries live in app.infrastructure.cache.versioned)."""
from uuid import UUID

from app.infrastructure.cache.versioned import invalidate
from app.security.encryption import hash_lookup

DSO_CLINIC_LIST_TTL_SECONDS = 300


def value_part(value: object | None) -> str:
    return str(value) if value is not None else "none"


def dso_clinic_list_scope(dso_id: UUID) -> str:
    return f"dso_clinics:dso:{dso_id}"


def dso_clinic_list_cache_Key(
        *,
        dso_id: UUID,
        user_id: UUID,
        search: str | None,
        status_filter: str | None,
        limit: int,
        offset: int
) -> str:
    return (
        f"dso_clinics:list:dso:{dso_id}:"
        f"user:{user_id}:"
        f"search:{hash_lookup(search) if search else 'none'}:"
        f"status:{value_part(status_filter)}:"
        f"limit:{limit}:"
        f"offset:{offset}"
    )


async def invalidate_dso_clinic_list_cache(*, dso_id: UUID) -> None:
    await invalidate(dso_clinic_list_scope(dso_id))
