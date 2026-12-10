"""Send money from a DSO's treasury to one of its clinics' wallets (owner, 2026-12-10).

A wallet is a balance in FumiSync's ledger, not a ToroForge wallet: the money behind every
balance sits in FumiSync's one project wallet (billing.project_wallet). So a transfer moves no
money anywhere. It is two ledger entries and two balance changes, saved together: the treasury's
debit and the clinic's credit. No provider is called, so it is done the moment it is saved, and
nothing is ever "being confirmed".

A transfer names the clinic and its wallet's address (domain.wallet_address), and both must agree
(owner, 2026-12-10): the address must be that clinic's wallet, so neither the DSO's own treasury nor a
wallet outside the DSO is ever paid by mistake. A mistyped address is refused before anything else.

The Idempotency-Key makes a retry safe: the same key, clinic and amount answers with the transfer
already made (reused), never a second one; the same key with another clinic or amount is refused.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.wallet_address import normalize_address
from app.infrastructure.cache.toroforge_billing_cache import invalidate_billing_scope
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import (
    LedgerDirection, LedgerEntryType, LedgerStatus, PaymentProvider, RegisteredClinics, Wallet, WalletLedgerEntry,
    WalletStatus, WalletTransfer, WalletTransferStatus, WalletType,
)
from app.security.encryption import hash_lookup
from app.services.audit_logs import money, person_by_id, record_event
from app.services.billing import transfer_notices
from app.services.billing.money import MAX_MINOR, coerce_amount_decimal, to_amount_minor

logger = logging.getLogger(__name__)


class WalletTransferService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def transfer_from_dso_to_clinic(self, *, dso_id: UUID, clinic_id: UUID, to_address: str, amount: str,
                                          currency: str, idempotency_key: str,
                                          initiated_by_user_id: UUID) -> dict[str, Any]:
        key = idempotency_key.strip()
        if not key:
            raise ToroForgeValidationError("Idempotency-Key is required")
        address = normalize_address(to_address)
        if address is None:
            raise ToroForgeValidationError("That isn't a FumiSync wallet address. Check it for typos.")
        currency = currency.strip().upper()
        if currency != "USD":
            raise ToroForgeValidationError("Unsupported transfer currency")
        amount_minor = to_amount_minor(amount=coerce_amount_decimal(amount), currency=currency)
        scoped_key = f"transfer:{dso_id}:{hash_lookup(key)}"

        clinic = await self.db.get(RegisteredClinics, clinic_id)
        if clinic is None:
            raise ToroForgeValidationError("Clinic not found")
        if clinic.dso_id != dso_id:
            raise ToroForgeValidationError("Clinic does not belong to this DSO")

        try:
            # Both wallets locked together, always in the same order (by id): two transfers from
            # one treasury take turns, and each sees the balance the other left.
            wallets = (await self.db.scalars(select(Wallet).where(or_(
                and_(Wallet.dso_id == dso_id, Wallet.wallet_type == WalletType.DSO_TREASURY),
                and_(Wallet.clinic_id == clinic_id, Wallet.wallet_type == WalletType.CLINIC),
            )).order_by(Wallet.id).with_for_update().execution_options(populate_existing=True))).all()
            sender = next((w for w in wallets if w.wallet_type == WalletType.DSO_TREASURY), None)
            receiver = next((w for w in wallets if w.wallet_type == WalletType.CLINIC), None)
            if sender is None:
                raise ToroForgeValidationError("DSO treasury wallet not found")
            if receiver is None:
                raise ToroForgeValidationError("Clinic wallet not found")
            if receiver.address != address:
                raise ToroForgeValidationError(f"That address is not {clinic.clinic_name}'s wallet")

            existing = await self.db.scalar(select(WalletTransfer).where(WalletTransfer.idempotency_key == scoped_key))
            if existing is not None:
                return await self._reused(existing, receiver=receiver, amount_minor=amount_minor, currency=currency)

            validate_transfer(sender=sender, receiver=receiver, currency=currency, amount_minor=amount_minor)

            now = datetime.now(timezone.utc)
            transfer = WalletTransfer(
                id=uuid4(), from_wallet_id=sender.id, to_wallet_id=receiver.id,
                initiated_by_user_id=initiated_by_user_id, amount_minor=amount_minor, currency=currency,
                status=WalletTransferStatus.COMPLETED, idempotency_key=scoped_key, completed_at=now)
            sender.cached_balance_minor -= amount_minor
            receiver.cached_balance_minor += amount_minor
            group = uuid4()
            debit = _entry(transfer, sender, receiver, group, now, LedgerEntryType.TRANSFER_OUT, LedgerDirection.DEBIT)
            credit = _entry(transfer, receiver, sender, group, now, LedgerEntryType.TRANSFER_IN, LedgerDirection.CREDIT)
            self.db.add_all([transfer, debit, credit])
            await self.record_transfer_event(transfer, receiver)
            await transfer_notices.tell_clinic(self.db, transfer, receiver)  # the clinic's team, in the bell
            await self.db.commit()
        except IntegrityError:
            # A retry with the same key saved it first: answer with that transfer.
            await self.db.rollback()
            existing = await self.db.scalar(select(WalletTransfer).where(WalletTransfer.idempotency_key == scoped_key))
            if existing is None:
                raise
            receiver = await self.db.get(Wallet, existing.to_wallet_id)
            return await self._reused(existing, receiver=receiver, amount_minor=amount_minor, currency=currency)
        except Exception:
            await self.db.rollback()
            raise

        await invalidate_billing_scope(clinic_id=receiver.clinic_id, dso_id=sender.dso_id)
        logger.info("A DSO sent money to a clinic's wallet", extra={"wallet_transfer_id": str(transfer.id)})
        return {**transfer_result(transfer, reused=False),
                "sender_ledger_entry_id": str(debit.id), "receiver_ledger_entry_id": str(credit.id),
                "sender_new_cached_balance_minor": sender.cached_balance_minor,
                "receiver_new_cached_balance_minor": receiver.cached_balance_minor}

    async def _reused(self, existing: WalletTransfer, *, receiver: Wallet | None, amount_minor: int,
                      currency: str) -> dict[str, Any]:
        if receiver is None or (existing.to_wallet_id, existing.amount_minor, existing.currency) != (
                receiver.id, amount_minor, currency):
            raise ToroForgeValidationError("Idempotency key conflicts with an existing transfer")
        answer = transfer_result(existing, reused=True)  # before the rollback, which expires every row read
        await self.db.rollback()  # nothing to save: let the wallets go
        return answer

    async def record_transfer_event(self, transfer: WalletTransfer, receiver: Wallet) -> None:
        """One row in the DSO's log, named after the person who sent it. The clinic's wallet
        activity already shows what reached it."""
        name = await self.db.scalar(select(RegisteredClinics.clinic_name).where(RegisteredClinics.id == receiver.clinic_id))
        record_event(self.db, by=await person_by_id(self.db, transfer.initiated_by_user_id),
                     action="transfer_completed", category="money", status="success",
                     summary=f"Sent {money(transfer.amount_minor, transfer.currency)} to {name}",
                     target=name, dso_id=receiver.dso_id, entity_type="wallet_transfer", entity_id=transfer.id)


def validate_transfer(*, sender: Wallet, receiver: Wallet, currency: str, amount_minor: int) -> None:
    if sender.status != WalletStatus.ACTIVE:
        raise ToroForgeValidationError("DSO treasury wallet is not active")
    if receiver.status != WalletStatus.ACTIVE:
        raise ToroForgeValidationError("Clinic wallet is not active")
    if receiver.dso_id and receiver.dso_id != sender.dso_id:
        raise ToroForgeValidationError("Receiver clinic wallet does not belong to this DSO")
    if sender.currency.strip().upper() != currency:
        raise ToroForgeValidationError("DSO treasury wallet currency does not match transfer currency")
    if receiver.currency.strip().upper() != currency:
        raise ToroForgeValidationError("Clinic wallet currency does not match transfer currency")
    if sender.cached_balance_minor < amount_minor:
        raise ToroForgeValidationError("DSO treasury wallet has insufficient balance")
    if receiver.cached_balance_minor + amount_minor > MAX_MINOR:
        raise ToroForgeValidationError("Clinic wallet balance would exceed supported limits")


def transfer_result(transfer: WalletTransfer, *, reused: bool) -> dict[str, Any]:
    return {"wallet_transfer_id": str(transfer.id), "status": transfer.status.value,
            "from_wallet_id": str(transfer.from_wallet_id), "to_wallet_id": str(transfer.to_wallet_id),
            "amount_minor": transfer.amount_minor, "currency": transfer.currency, "reused": reused}


def _entry(transfer: WalletTransfer, wallet: Wallet, counterparty: Wallet, group: UUID, now: datetime,
           entry_type: LedgerEntryType, direction: LedgerDirection) -> WalletLedgerEntry:
    side = "debit" if direction == LedgerDirection.DEBIT else "credit"
    return WalletLedgerEntry(
        wallet_id=wallet.id, counterparty_wallet_id=counterparty.id, transaction_group_id=group,
        entry_type=entry_type, direction=direction, status=LedgerStatus.POSTED,
        amount_minor=transfer.amount_minor, currency=transfer.currency, balance_after_minor=wallet.cached_balance_minor,
        provider=PaymentProvider.INTERNAL, reference_type="wallet_transfer", reference_id=str(transfer.id),
        idempotency_key=f"{transfer.idempotency_key}:ledger:{side}", details={"stage": "transfer_completed"},
        posted_at=now)
