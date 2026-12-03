"""Scopes, keys and lifetimes of the audit-log page caches (entries live in app.infrastructure.cache.versioned).

A log only grows: rows are never changed or deleted, and new ones are always the newest. So
only the first page (no cursor) ever changes; an older page, read from a cursor, stays as it
is. The first page is kept briefly, the rest for long. A new row also drops its logs' pages
as soon as the request that wrote it ends (versioned.note_changed); the short life of the
first page covers rows written outside a request (the worker, our team's tools).
"""
from uuid import UUID

from app.security.encryption import hash_lookup

FIRST_PAGE_TTL = 60          # seconds
OLDER_PAGE_TTL = 60 * 60


def audit_log_scope(kind: str, scope_id: UUID) -> str:
    """kind: "clinic" or "dso"."""
    return f"audit_log:{kind}:{scope_id}"


def page_cache_key(*, kind: str, scope_id: UUID, category: str | None, cursor: str | None, limit: int) -> str:
    return f"audit_log_page:{kind}:{scope_id}:{category or 'all'}:{limit}:{hash_lookup(cursor or 'first')}"


def page_ttl_seconds(cursor: str | None) -> int:
    return OLDER_PAGE_TTL if cursor else FIRST_PAGE_TTL
