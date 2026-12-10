"""Switching a DSO's clinic back on (owner, 2026-12-09).

The DSO's admins and managers may, as they may switch one off. What happens to the clinic's
appointments depends on how long it was off:

- 30 days or less: it goes on from where it stopped. Its dental system sends again every change
  made since the switch-off (practice_changes.connect, from changes_resend_from), and the CRM
  changes that waited in its line go on, each checked against the CRM first (clinic_line).
- More than 30 days: it starts again like a new clinic: its keys tested, then its appointments of
  the coming 60 days copied to the CRM, then live syncing (first_load.start_again).
- Its first load had not finished when it was switched off: its start goes on from the key test.
- Its DSO shares one dental-system database: the DSO's one sending carries every clinic's
  changes, so it cannot send again only this clinic's. It starts again like a new clinic,
  however long it was off.

Changes made in the CRM while it was off were turned away by its webhook, and are not fetched.
disabled_at is kept: the line reads it as the last time the clinic was switched off.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.infrastructure import line_queue
from app.models.entities import RegisteredClinics
from app.services import first_load, practice_changes
from app.services.clinic_connections import PRACTICE
from app.services.clinic_health import as_utc

CATCH_UP_FOR = timedelta(days=30)  # owner, 2026-12-09
CATCHING_UP, STARTING_AGAIN = "catching_up", "starting_again"
# Why a clinic starts again, in the words people are told (clinic_notices).
OFF_TOO_LONG = "It was off for more than 30 days"
SHARED_DATABASE = "Its DSO shares one dental-system database with its other clinics"
NOT_STARTED = "Its first load had not finished when it was switched off"


@dataclass(frozen=True)
class SwitchedOn:
    how: str                  # CATCHING_UP or STARTING_AGAIN
    why: str | None = None    # STARTING_AGAIN: one of the reasons above


async def switch_on(db, clinic: RegisteredClinics, *, now: datetime) -> SwitchedOn:
    """How the switched-off clinic goes on. Sets it up in the caller's transaction, which
    switches the clinic on; asks no system. The caller rings the worker after its commit (ring)."""
    practice = clinic.connection(PRACTICE)
    if practice is None:
        return SwitchedOn(CATCHING_UP)  # no dental system to ask: its CRM changes go on
    off_since = as_utc(clinic.disabled_at) if clinic.disabled_at is not None else None
    why = (SHARED_DATABASE if await practice_changes.shares_database(db, clinic)
           else NOT_STARTED if practice.first_load_done_at is None
           else OFF_TOO_LONG if off_since is None or now - off_since > CATCH_UP_FOR else None)
    if why is not None:
        practice.first_load_done_at = None
        practice.changes_owed_from = practice.changes_resend_from = practice.changes_check_at = None
        await first_load.start_again(db, clinic)
        return SwitchedOn(STARTING_AGAIN, why)
    practice.changes_resend_from = off_since
    practice.changes_check_at = None  # due at the next sweep, should the job be lost
    return SwitchedOn(CATCHING_UP)


async def ring(clinic_id, how: str) -> None:
    """After the commit: the worker starts it now, and works through what waited in its line."""
    if how == STARTING_AGAIN:
        await line_queue.ring_first_load(clinic_id)
    else:
        await line_queue.ring_resend_practice_changes(clinic_id)
    await line_queue.wake_clinic(clinic_id)
