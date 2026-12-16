"""NexHealth's webhook: the changes of Dentrix, Eaglesoft and Dentrix Enterprise, and what became of
the bookings FumiSync sent them (owner, 2026-12-16: by webhook, not by reading every 5 minutes).

POST /webhook/practice/nexhealth, one address for every practice: our team registers it once
(tools.installed_systems webhook-endpoint) and subscribes each practice when its clinic is linked.
Each message is checked to be NexHealth's (its signature, with the endpoint's secret), then goes to
the clinic at the subdomain and location it names (practice_installs):

- appointment_created / appointment_updated: a change read from the dental system. A change
  FumiSync sent shows as one too once written, so it settles that first (practice_writes), then
  goes to the same intake as Open Dental's webhook (accept_practice_changes), which drops what the
  CRM already shows, our own changes coming back included.
- appointment_insertion.<result>, appointment_updated.<failed|timed_out|incomplete>: what became of
  a booking or change FumiSync sent (practice_writes).

Answered 2xx unless something should come again: a message for no clinic of ours, or one that
cannot be read, is dropped (NexHealth would send it seven times more over 11 hours for nothing).
A failure to save it answers 500, so NexHealth sends it again. A change at the front desk whose
message was lost, the read every 30 minutes brings (practice_polling); what became of a write
FumiSync sent is known only by its message (owner, 2026-12-16): one lost leaves it Pending.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from sqlalchemy import select

from app.config import settings
from app.domain.dental_systems import INSTALLED_SYSTEMS
from app.domain.errors import UnexpectedAnswer
from app.integrations.practice.nexhealth.adapter import as_event
from app.integrations.practice.nexhealth.webhooks import CHANGED, INSERTION, read_message, signed_by_nexhealth
from app.integrations.practice.registry import practice_events_for, practice_provider
from app.models.entities import PracticeInstall, RegisteredClinics
from app.services import practice_writes
from app.services.clinic_connections import PRACTICE
from app.services.clinic_time import zone
from app.services.errors import PermissionDenied
from app.services.practice_webhook_service import accept_practice_changes

logger = logging.getLogger(__name__)


async def take(db, *, body: bytes, headers: Mapping[str, str]) -> str:
    """One message: what became of it ("taken", "written", "resend", "ignored", ...)."""
    if not signed_by_nexhealth(body, timestamp=headers.get("timestamp"), signature=headers.get("signature"),
                               secret=settings.nexhealth_webhook_secret.strip()):
        logger.warning("A webhook message not signed with FumiSync's endpoint secret was refused")
        raise PermissionDenied("invalid webhook signature")
    try:
        message = read_message(body)
    except UnexpectedAnswer as exc:
        logger.warning("A webhook message could not be read; dropped", extra={"error": str(exc)})
        return "ignored"
    row = message.appointment
    if row is None or message.location_id is None:
        logger.info("A webhook message about no appointment; dropped", extra={"event": message.name})
        return "ignored"
    clinic = await _clinic_at(db, message.subdomain, message.location_id)
    if clinic is None:
        await db.commit()
        logger.info("A webhook message for no clinic of ours; dropped",
                    extra={"event": message.name, "location_id": message.location_id})
        return "ignored"

    if message.event == INSERTION and message.result:
        return await practice_writes.booking_answered(db, clinic, result=message.result, row=row,
                                                      at=message.event_time)
    if message.event not in CHANGED:
        await db.commit()
        return "ignored"
    if message.event == "appointment_updated":
        settled = await practice_writes.change_answered(db, clinic, result=message.result, row=row,
                                                        at=message.event_time)
        if message.result:
            return settled  # a change FumiSync sent that was not written: nothing changed there
    clinic = await db.get(RegisteredClinics, clinic.id, populate_existing=True)
    taken = await accept_practice_changes(db, clinic, events=[as_event(row, zone(clinic.clinic_timezone))],
                                          reader=practice_events_for(practice_provider(clinic)))
    return "taken" if taken.get("queued") else "nothing to do"


async def _clinic_at(db, subdomain: str, location_id: int) -> RegisteredClinics | None:
    install = await db.scalar(select(PracticeInstall).where(
        PracticeInstall.subdomain == subdomain, PracticeInstall.location_id == location_id))
    if install is None:
        return None
    clinic = await db.get(RegisteredClinics, install.clinic_id)
    practice = clinic.connection(PRACTICE) if clinic is not None else None
    if practice is None or practice.provider not in INSTALLED_SYSTEMS:
        return None
    return clinic
