"""FumiSync's project wallet at ToroForge (owner, 2026-12-10).

Every customer's wallet is a balance in FumiSync's ledger. The money behind all of those
balances sits in one place: the project wallet ConnectW gave FumiSync, already verified and able
to take cards. Every card top-up is paid into it (funding_service), and nothing a customer spends
moves money there: their balance in our ledger goes down, and that is all.

So the project wallet must always hold at least every balance together; what it holds beyond
that is FumiSync's (fees, and what customers have spent). The worker's sweep compares the two
once a day (compare); a shortfall is an error for our team.
"""
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.entities import Wallet
from app.services.billing.money import extract_address_balance_minor


def pay_to_address() -> str:
    """The address every top-up is paid into: settings.toroforge_project_address, or the admin
    address when that is empty (the admin wallet is the project wallet)."""
    return (settings.toroforge_project_address or settings.toroforge_admin).strip()


@dataclass(frozen=True)
class Comparison:
    currency: str
    balances_minor: int  # every customer's balance in FumiSync's ledger, together
    project_minor: int   # what the project wallet holds on Toronet

    @property
    def short_minor(self) -> int:
        """How much less the project wallet holds than the balances: 0 when all is well."""
        return max(self.balances_minor - self.project_minor, 0)


async def compare(db: AsyncSession, payments, *, currency: str = "USD") -> Comparison:
    """The balances against the project wallet. payments: ToroForge's payment client (its
    read-only address balance query). Raises what that query raises."""
    balances = int(await db.scalar(select(func.coalesce(func.sum(Wallet.cached_balance_minor), 0))
                                   .where(Wallet.currency == currency)) or 0)
    response = await payments.get_address_balance(address=pay_to_address())
    return Comparison(currency=currency, balances_minor=balances,
                      project_minor=extract_address_balance_minor(balance_response=response, currency=currency))
