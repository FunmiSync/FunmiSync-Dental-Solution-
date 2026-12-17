"""Settling outside actions whose outcome is unknown, from their providers, with no command to run
(owner, 2026-12-09). Two jobs, each on its own (review, 2026-12-16: one job asked about the wallets'
first, so a slow ToroForge held the dental systems' bookings up behind it, and a job stopped at its
time limit never reached them at all):

- wallet_checks_job: the wallets', all asked of ToroForge. Funding starts whose checkout link never
  came back (reconciliation_service.auto_resolve, FUNDING), for half its time at most, then top-ups
  nobody finished paying (billing.top_up_confirmation: added when paid, closed after an hour).
- stuck_operations_job: the dental systems' and the CRMs': a patient or a booking whose answer was
  lost (reconciliation_service.auto_resolve, OPERATIONS).

A wallets' job that could not settle the top-ups fails (review, 2026-12-17): it logged the trouble
and answered "settled" all the same, so the queue showed a job that had done its work while no
top-up was being added or closed. It still does the funding starts first, and what those came to
is in its log line; then the failure goes on to the queue, which keeps the job among its failed
ones for a day. The next sweep rings a new one, as before.

The recovery sweep rings each while it has something stuck. Each stops taking more once it has
worked BUDGET, well inside its job's time limit: neither holds the clinics' worker long (the clinic
lines wait behind whatever job it is on), and what it did not reach is asked on its next run. A
transfer is never stuck: it is a move in FumiSync's ledger.

Each asks only read questions; what stays unclear is left for a person
(tools.stuck_operations list / resolve).
"""
import asyncio
import logging
import time
from contextlib import asynccontextmanager

from app.infrastructure.database import worker_session
from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.config import get_toroforge_config
from app.infrastructure.providers.toroforge.payment_client import ToroForgePaymentClient
from app.infrastructure.workers.appointments import _run_job
from app.integrations.practice.registry import practice_system_for
from app.services import reconciliation_service as reconciliation
from app.services.billing import top_up_confirmation
from app.services.reconciliation_checks import ProviderChecks

logger = logging.getLogger(__name__)

# Seconds a job takes new questions for. Each question is bounded by its provider's own timeout,
# so a job ends within its time limit (line_queue.STUCK_TIMEOUT).
BUDGET = 3 * 60
# The wallets' job asks about funding starts for this share of its time at most, then the top-ups
# have the rest (review, 2026-12-16: many funding starts could take all of it, and the top-ups none).
FUNDING_STARTS_SHARE = 0.5


@asynccontextmanager
async def provider_checks(db):
    """The read-only questions to ToroForge and the dental systems, on one ToroForge connection."""
    client = ToroForgeClient(config=get_toroforge_config(), breaker=ToroForgeClient.toroforge_breaker)
    try:
        yield ProviderChecks(db, payments=ToroForgePaymentClient(client), practice_for=practice_system_for)
    finally:
        await client.aclose()


def wallet_checks_job():
    """The job line_queue.WALLET_CHECKS_JOB names."""
    return asyncio.run(_run_job(settle_wallet_checks()))


def stuck_operations_job():
    """The job line_queue.STUCK_OPERATIONS_JOB names."""
    return asyncio.run(_run_job(settle_stuck_operations()))


def stuck_actions_job():
    """A job queued before the two were apart (2026-12-16), still waiting when the new code came:
    both, one after the other."""
    return asyncio.run(_run_job(_both()))


async def _both() -> dict:
    operations, wallets = await settle_stuck_operations(), await settle_wallet_checks()
    return {**operations, **wallets}


async def settle_wallet_checks(*, budget: float = BUDGET) -> dict:
    started = time.monotonic()
    until = started + budget
    counts: dict[str, int] = {}
    async with worker_session() as db, provider_checks(db) as checks:
        for result in await reconciliation.auto_resolve(db, checks, kinds=reconciliation.FUNDING,
                                                        until=started + budget * FUNDING_STARTS_SHARE):
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
        try:
            for outcome, count in (await top_up_confirmation.settle(db, checks.payments, until=until)).items():
                counts[f"top-up {outcome}"] = count
        except Exception:
            # Not "settled": the failure goes on to the queue, which marks the job failed.
            logger.exception("Could not settle the top-ups nobody finished paying: the wallets' job failed",
                             extra={"funding_starts": dict(counts)})
            await db.rollback()
            raise
    return {"status": "settled", **counts}


async def settle_stuck_operations(*, budget: float = BUDGET) -> dict:
    until = time.monotonic() + budget
    counts: dict[str, int] = {}
    async with worker_session() as db, provider_checks(db) as checks:
        for result in await reconciliation.auto_resolve(db, checks, kinds=reconciliation.OPERATIONS, until=until):
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
    return {"status": "settled", **counts}
