"""Keys and scopes of the billing pages' cache (entries live in app.infrastructure.cache.versioned).

Versioned (Codex review #5, 2026-12-09): a page built before a wallet was created, funded or
paid from is saved under the old version, where nobody looks, instead of being put back over
the new one for five minutes."""
from uuid import UUID

from app.infrastructure.cache.versioned import invalidate

DSO_BILLING_TTL_SECONDS = 300
CLINIC__BILLING_TTL_SECONDS = 300


def dso_billing_scope(*, dso_id: UUID) -> str:
    return f"billing:dso:{dso_id}"


def clinic_billing_scope(*, clinic_id: UUID) -> str:
    return f"billing:clinic:{clinic_id}"


def dso_billing_cache_key(*, dso_id: UUID) -> str:
    return f"billing:command-center:dso:{dso_id}"


def clinic_billing_cache_key(*, clinic_id: UUID) -> str:
    return f"billing:command-center:clinic:{clinic_id}"


async def invalidate_dso_billing_cache(*, dso_id: UUID) -> None:
    await invalidate(dso_billing_scope(dso_id=dso_id))


async def invalidate_clinic_billing_cache(*, clinic_id: UUID, dso_id: UUID | None = None) -> None:
    await invalidate(clinic_billing_scope(clinic_id=clinic_id))
    if dso_id is not None:
        await invalidate_dso_billing_cache(dso_id=dso_id)


async def invalidate_billing_scope(*, clinic_id: UUID | None, dso_id: UUID | None) -> None:
    # Each scope on its own (versioned.invalidate), so a failed clinic invalidation still reaches the DSO.
    await invalidate(*[scope for scope in (clinic_billing_scope(clinic_id=clinic_id) if clinic_id else None,
                                           dso_billing_scope(dso_id=dso_id) if dso_id else None) if scope])
