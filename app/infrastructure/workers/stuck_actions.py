"""Settling outside actions whose outcome is unknown, from their providers, with no command to run
(owner, 2026-12-09).

- stuck_actions_job: rung by the recovery sweep while anything is stuck. Top-ups nobody finished
  paying (billing.top_up_confirmation: added when paid, closed after an hour), and every other
  stuck action (reconciliation_service.auto_resolve: a funding start, a patient or booking in the
  dental system). A transfer is never stuck: it is a move in FumiSync's ledger.

Each asks only read questions; what stays unclear is left for a person
(tools.stuck_operations list / resolve).
"""
import asyncio
import logging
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


@asynccontextmanager
async def provider_checks(db):
    """The read-only questions to ToroForge and the dental systems, on one ToroForge connection."""
    client = ToroForgeClient(config=get_toroforge_config(), breaker=ToroForgeClient.toroforge_breaker)
    try:
        yield ProviderChecks(db, payments=ToroForgePaymentClient(client), practice_for=practice_system_for)
    finally:
        await client.aclose()


def stuck_actions_job():
    """The job line_queue.STUCK_ACTIONS_JOB names."""
    return asyncio.run(_run_job(settle_stuck_actions()))


async def settle_stuck_actions() -> dict:
    counts: dict[str, int] = {}
    async with worker_session() as db, provider_checks(db) as checks:
        try:
            for outcome, count in (await top_up_confirmation.settle(db, checks.payments)).items():
                counts[f"top-up {outcome}"] = count
        except Exception:
            await db.rollback()
            logger.exception("Could not settle the top-ups nobody finished paying")
        for result in await reconciliation.auto_resolve(db, checks):
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
    return {"status": "settled", **counts}

