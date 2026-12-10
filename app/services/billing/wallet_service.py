"""A customer's wallet: a balance in FumiSync's ledger (owner, 2026-12-10).

FumiSync issues it at once, from a name (the clinic's name is fine), with an address of its own
(FSW-XXXX-XXXX-XXXX, domain.wallet_address). No ToroForge wallet, no KYC, no password: the money
behind every balance is in FumiSync's own project wallet at ToroForge (billing.project_wallet),
which is KYC-verified and takes cards. A DSO sends to its clinic's wallet by its address
(billing.wallet_transfer_service).

The address is unique; the name need not be (owner, 2026-12-10). A clinic has one wallet and a DSO
one treasury (the database's unique rules), so asking again answers with the wallet already there,
whatever name is sent: a retry never fails.
"""
from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.wallet_address import new_address
from app.infrastructure.cache.toroforge_billing_cache import invalidate_billing_scope
from app.models.entities import Dso, RegisteredClinics, Wallet, WalletStatus, WalletType
from app.services.audit_logs import person_by_id, record_event, wallet_log
from app.services.errors import InvalidRequest, NotFound

logger = logging.getLogger(__name__)

MAX_NAME = 80
# Draws of a new address before giving up. A second is about one chance in tens of quadrillions.
ADDRESS_DRAWS = 3


@dataclass(frozen=True)
class OpenedWallet:
    wallet: Wallet
    created: bool  # False: the clinic or DSO already had it


def clean_name(name: str) -> str:
    """The name as shown: spaces trimmed, and runs of them made one."""
    cleaned = " ".join(name.split())
    if not cleaned:
        raise InvalidRequest("Give the wallet a name.")
    if len(cleaned) > MAX_NAME:
        raise InvalidRequest(f"A wallet's name can be at most {MAX_NAME} characters.")
    if any(unicodedata.category(char).startswith("C") for char in cleaned):
        raise InvalidRequest("A wallet's name can only have letters, numbers, spaces and punctuation.")
    return cleaned


def scope_wallet_query(wallet_type: WalletType, clinic_id: UUID | None, dso_id: UUID | None):
    """The one wallet of this type for the clinic or the DSO."""
    if wallet_type == WalletType.CLINIC:
        return select(Wallet).where(Wallet.wallet_type == wallet_type, Wallet.clinic_id == clinic_id)
    return select(Wallet).where(Wallet.wallet_type == wallet_type, Wallet.dso_id == dso_id)


class WalletService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def open_clinic_wallet(self, *, clinic_id: UUID, name: str, by_user_id: UUID) -> OpenedWallet:
        clinic = await self.db.get(RegisteredClinics, clinic_id)
        if clinic is None:
            raise NotFound("Clinic not found")
        return await self._open(WalletType.CLINIC, clinic_id=clinic.id, dso_id=clinic.dso_id, name=name,
                                by_user_id=by_user_id)

    async def open_dso_wallet(self, *, dso_id: UUID, name: str, by_user_id: UUID) -> OpenedWallet:
        if await self.db.get(Dso, dso_id) is None:
            raise NotFound("DSO not found")
        return await self._open(WalletType.DSO_TREASURY, clinic_id=None, dso_id=dso_id, name=name,
                                by_user_id=by_user_id)

    async def _open(self, wallet_type: WalletType, *, clinic_id: UUID | None, dso_id: UUID | None, name: str,
                    by_user_id: UUID) -> OpenedWallet:
        name = clean_name(name)
        scope = scope_wallet_query(wallet_type, clinic_id, dso_id)
        existing = await self.db.scalar(scope)
        if existing is not None:
            return OpenedWallet(existing, created=False)
        actor = await person_by_id(self.db, by_user_id)

        for _ in range(ADDRESS_DRAWS):
            address = new_address()
            wallet = Wallet(id=uuid4(), wallet_type=wallet_type, clinic_id=clinic_id, dso_id=dso_id, name=name,
                            address=address, status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0,
                            auto_debit_enabled=True)
            self.db.add(wallet)
            record_event(self.db, by=actor, action="wallet_created", category="money",
                         summary=f"Created the wallet {name}", target=name, entity_type="wallet",
                         entity_id=wallet.id, **wallet_log(wallet))
            try:
                await self.db.commit()
                break
            except IntegrityError:
                # Another request saved first: the same clinic's wallet (a retry, answered with
                # it). Or the address drawn was already a wallet's: draw another.
                await self.db.rollback()
                existing = await self.db.scalar(scope)
                if existing is not None:
                    return OpenedWallet(existing, created=False)
                if not await self._address_taken(address):
                    raise
        else:
            raise RuntimeError(f"No free wallet address in {ADDRESS_DRAWS} draws")
        await invalidate_billing_scope(clinic_id=clinic_id, dso_id=dso_id)
        logger.info("A wallet was opened", extra={"wallet_id": str(wallet.id), "wallet_type": wallet_type.value})
        return OpenedWallet(wallet, created=True)

    async def _address_taken(self, address: str) -> bool:
        return await self.db.scalar(select(Wallet.id).where(Wallet.address == address).limit(1)) is not None
