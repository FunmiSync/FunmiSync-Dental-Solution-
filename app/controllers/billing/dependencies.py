"""FastAPI dependency that builds the funding service per request: it opens one ToroForge HTTP
client, hands it to the service, and closes it when the request finishes. Funding is the only
billing work that calls ToroForge; wallets and transfers are FumiSync's own ledger."""
from collections.abc import AsyncIterator

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.config import get_toroforge_config
from app.infrastructure.providers.toroforge.payment_client import ToroForgePaymentClient
from app.services.billing.funding_service import ToroForgeFundingService


async def get_toroforge_funding_service(db: AsyncSession = Depends(get_db)) -> AsyncIterator[ToroForgeFundingService]:
    client = ToroForgeClient(config=get_toroforge_config(), breaker=ToroForgeClient.toroforge_breaker)
    try:
        yield ToroForgeFundingService(db=db, payment_client=ToroForgePaymentClient(client))
    finally:
        await client.aclose()
