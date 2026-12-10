"""Settling outside actions whose outcome is unknown, from their providers, with no command to run
(owner, 2026-12-09).

- transfer_check_job: one treasury transfer ToroForge never answered, looked up on Toronet at the
  time it was booked for (1, 2, 5, 10, 20, 30 minutes after it was sent, then every 30 minutes);
  each look books the next (services.billing.transfer_confirmation).
- stuck_actions_job: rung by the recovery sweep while anything is stuck. Transfers whose look is
  due (Redis lost the booking), transfers closed as not sent still watched for a late arrival,
  top-ups nobody finished paying (billing.top_up_confirmation: added when paid, expired after a
  day), and every other stuck action (reconciliation_service.auto_resolve: a wallet's key or name,
  a password change, a funding start, a patient or booking in the dental system).

Each asks only read questions; what stays unclear is left for a person
(tools.stuck_operations list / resolve).
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from uuid import UUID

from app.infrastructure import line_queue
from app.infrastructure.database import worker_session
from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.config import get_toroforge_config
from app.infrastructure.providers.toroforge.keystore_client import ToroForgeKeyStoreClient
from app.infrastructure.providers.toroforge.payment_client import ToroForgePaymentClient
from app.infrastructure.providers.toroforge.tns_client import ToroForgeTNSClient
from app.infrastructure.providers.toroforge.wallet_transfer_client import ToroForgeWalletTransferClient
from app.infrastructure.workers.appointments import _run_job
from app.integrations.practice.registry import practice_system_for
from app.models.entities import WalletTransfer
from app.services import reconciliation_service as reconciliation
from app.services.billing import top_up_confirmation, transfer_confirmation
from app.services.reconciliation_checks import ProviderChecks

logger = logging.getLogger(__name__)


@asynccontextmanager
async def provider_checks(db):
    """The read-only questions to ToroForge and the dental systems, on one ToroForge connection."""
    client = ToroForgeClient(config=get_toroforge_config(), breaker=ToroForgeClient.toroforge_breaker)
    try:
        yield ProviderChecks(
            db, transfers=ToroForgeWalletTransferClient(client), payments=ToroForgePaymentClient(client),
            tns=ToroForgeTNSClient(client), keystore=ToroForgeKeyStoreClient(client), practice_for=practice_system_for)
    finally:
        await client.aclose()


def transfer_check_job(transfer_id: UUID):
    """The job line_queue.TRANSFER_CHECK_JOB names."""
    return asyncio.run(_run_job(check_transfer(transfer_id)))


async def check_transfer(transfer_id: UUID) -> dict:
    async with worker_session() as db, provider_checks(db) as checks:
        outcome = await transfer_confirmation.check(db, transfer_id, checks)
        await _book_next(db, transfer_id, outcome)
    return {"status": outcome}


def stuck_actions_job():
    """The job line_queue.STUCK_ACTIONS_JOB names."""
    return asyncio.run(_run_job(settle_stuck_actions()))


async def settle_stuck_actions() -> dict:
    counts: dict[str, int] = {}
    async with worker_session() as db, provider_checks(db) as checks:
        for transfer_id in await transfer_confirmation.due(db):
            try:
                outcome = await transfer_confirmation.check(db, transfer_id, checks)
                await _book_next(db, transfer_id, outcome)
            except Exception:  # one transfer's trouble never stops the others
                await db.rollback()
                logger.exception("Could not check a transfer", extra={"wallet_transfer_id": str(transfer_id)})
                outcome = "error"
            counts[f"transfer {outcome}"] = counts.get(f"transfer {outcome}", 0) + 1
        try:
            counts["arrived late"] = await transfer_confirmation.watch_late(db, checks)
        except Exception:
            await db.rollback()
            logger.exception("Could not watch transfers closed as not sent")
        try:
            for outcome, count in (await top_up_confirmation.settle(db, checks.payments)).items():
                counts[f"top-up {outcome}"] = count
        except Exception:
            await db.rollback()
            logger.exception("Could not settle the top-ups nobody finished paying")
        for result in await reconciliation.auto_resolve(db, checks):
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
    return {"status": "settled", **counts}


async def _book_next(db, transfer_id: UUID, outcome: str) -> None:
    if outcome not in (transfer_confirmation.WAITING_STILL, transfer_confirmation.NEEDS_PERSON):
        return
    transfer = await db.get(WalletTransfer, transfer_id, populate_existing=True)
    if transfer is not None and transfer.next_check_at is not None:
        await line_queue.ring_transfer_check(transfer_id, at=transfer.next_check_at)
