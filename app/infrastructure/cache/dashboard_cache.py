"""Scopes of the Overview's copies (entries live in app.infrastructure.cache.refreshing).

What drops them, and what does not:
- A clinic's numbers and call list: its settings saved (its name, timezone and systems show on
  the page). Otherwise they refresh on their own time: a busy clinic changes every few seconds,
  and dropping them at each change would mean rebuilding without end.
- A DSO's numbers: a clinic added, or one renamed or moved to another timezone.
- Whether each of a DSO's clinics is on and what needs attention: the DSO clinic list's own
  scope (dso_clinic_page_cache), which every switch, health change and sync problem drops.
"""
from uuid import UUID

from app.infrastructure.cache.versioned import invalidate


def clinic_dashboard_scope(clinic_id: UUID) -> str:
    return f"dashboard:clinic:{clinic_id}"


def dso_dashboard_scope(dso_id: UUID) -> str:
    return f"dashboard:dso:{dso_id}"


async def invalidate_dashboards(*, clinic_id: UUID | None = None, dso_id: UUID | None = None) -> None:
    scopes = []
    if clinic_id is not None:
        scopes.append(clinic_dashboard_scope(clinic_id))
    if dso_id is not None:
        scopes.append(dso_dashboard_scope(dso_id))
    await invalidate(*scopes)
