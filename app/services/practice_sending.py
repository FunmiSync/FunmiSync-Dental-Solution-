"""What telling a dental system to send its changes to FumiSync is made of, whoever it is for: one
clinic (practice_changes) or every clinic of a DSO sharing one database (shared_practice_changes).

Asking the system to send (ask_to_send) or to stop (stop_sending), and what it answered (Outcome);
how often it is looked at again; and where its changes are owed from, on its own clock
(on_system_clock, from_system_clock). No dental system is asked inside a database transaction:
callers commit first.

One caller at a time per sending, across every FumiSync process (Codex review, 2026-12-09):
setting one up reads what exists, then makes what is missing. When the dental system is slow,
the daily look and a computer saved on the page (or a job tried again after a timeout) could
both read "nothing there yet", and both make it: every change would then be read and sent
twice until the next daily look removed the copy. A second caller finds the sending taken and
is answered as if the system were busy: asked again within minutes (SendingBusy).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from app.config import settings
from app.domain.errors import CredentialsRejected, IntegrationError, ProviderBusy, RequestRefused
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.infrastructure.work_lock import alone
from app.models.entities import RegisteredClinics
from app.services.clinic_time import zone

logger = logging.getLogger(__name__)

CHECK_AGAIN = timedelta(hours=24)   # a connected sending: is it still so?
RETRY_AFTER = timedelta(hours=1)    # the system could not be reached, refused, or reports a problem
BUSY_RETRY = timedelta(minutes=5)   # the system was busy: asked again at the next sweep
OWED_OVERLAP = timedelta(hours=1)   # what is set up starts this much before changes are owed from

# What the settings pages show.
NO_COMPUTER = "no_computer"
WAITING_FOR_FIRST_LOAD = "waiting_for_first_load"
CONNECTING = "connecting"
CONNECTED = "connected"
PROBLEM = "problem"

CANNOT_ASK = (IntegrationError, CircuitBreakerOpenError)  # down, slow, or an answer we cannot read


def now() -> datetime:
    return datetime.now(timezone.utc)


class SendingBusy(ProviderBusy):
    """Another FumiSync process is telling the dental system about this sending right now.
    Nothing was sent; asked again within minutes, as when the system itself is busy."""


@dataclass(frozen=True)
class Outcome:
    connected: bool | None   # None: the system could not be asked; it is asked again later
    problem: str | None = None
    busy: bool = False       # it could not be asked because it was busy: asked again within minutes
    delivered_until: datetime | None = None  # FeedState's: on the system's clock; None: it cannot say


def shared_changes_url(dso_id: UUID, provider: str) -> str:
    """Where a DSO's shared database sends its changes (controllers/webhooks/webhook_practice)."""
    return f"{settings.backend_base_url}/webhook/practice/{provider}/dso/{dso_id}"


def on_system_clock(clinic: RegisteredClinics, owed_from: datetime | None) -> datetime | None:
    """Where what is set up starts, on the dental system's clock (the clinic's wall clock: its
    documentation names no zone), OWED_OVERLAP early; None: from now."""
    if owed_from is None:
        return None
    moment = owed_from if owed_from.tzinfo else owed_from.replace(tzinfo=timezone.utc)
    return (moment - OWED_OVERLAP).astimezone(zone(clinic.clinic_timezone)).replace(tzinfo=None)


def from_system_clock(clinic: RegisteredClinics, moment: datetime) -> datetime:
    """A wall-clock time on the dental system's clock, as an exact moment (UTC)."""
    return moment.replace(tzinfo=zone(clinic.clinic_timezone)).astimezone(timezone.utc)


def next_look(outcome: Outcome, at: datetime) -> datetime:
    """When a sending is looked at again after this answer."""
    if outcome.connected is None:
        return at + (BUSY_RETRY if outcome.busy else RETRY_AFTER)
    return at + (CHECK_AGAIN if outcome.connected and not outcome.problem else RETRY_AFTER)


def _one_at_a_time(db, url: str):
    return alone(db, f"practice-sending:{url}", busy=SendingBusy)


async def ask_to_send(db, feed, *, url: str, computer: str, system: str, clinic_id: UUID,
                      start: datetime | None, keys_refused: str | None = None) -> Outcome:
    """Tell the system to send its changes to url from that computer (PracticeFeed.connect_feed),
    and what it answered. clinic_id: whose keys ask, for the logs. keys_refused: what to say when
    the system refuses them (by default, the clinic's own settings page's words)."""
    try:
        async with _one_at_a_time(db, url):
            state = await feed.connect_feed(url=url, computer=computer, start=start)
    except CredentialsRejected:
        return Outcome(False, keys_refused or f"{system} refused the clinic's keys. Save them again on this page.")
    except ProviderBusy as exc:
        logger.info("The dental system was busy; it is asked to send its changes again soon",
                    extra={"clinic_id": str(clinic_id), "reason": str(exc)})
        return Outcome(None, busy=True)
    except RequestRefused as exc:
        logger.warning("The dental system refused to send its changes",
                       extra={"clinic_id": str(clinic_id), "error": type(exc).__name__, "reason": str(exc)})
        return Outcome(False, f"{system} refused to send its changes to FumiSync. Check that FumiSync's key is "
                              f"enabled in {system}.")
    except CANNOT_ASK as exc:
        logger.warning("The dental system could not be asked to send its changes",
                       extra={"clinic_id": str(clinic_id), "error": type(exc).__name__})
        return Outcome(None)
    if not state.connected:
        return Outcome(False, f"{system} did not take the request to send its changes.")
    return Outcome(True, f"{system} reports: {state.problem}" if state.problem else None,
                   delivered_until=state.delivered_until)


async def stop_sending(db, feed, *, url: str) -> int:
    """Tell the system to stop sending its changes to url (PracticeFeed.disconnect_feed): how many
    it stopped. Raises as disconnect_feed does, or SendingBusy."""
    async with _one_at_a_time(db, url):
        return await feed.disconnect_feed(url=url)
