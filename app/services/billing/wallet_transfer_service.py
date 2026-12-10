"""A DSO's treasury sends money to one of its clinics' wallets, through ToroForge.

The money really moves on Toronet, from the treasury's address to the clinic's; our ledger records
what moved. The transfer and both pending ledger entries are saved before ToroForge is asked, so a
crash can never lose one.

When ToroForge never answers (owner, 2026-12-09), nobody knows whether the money moved, and
ToroForge has no reference or idempotency key that would let us send it again safely. So it is
never sent again from here: the DSO is told it is being confirmed, the worker finds out from
Toronet (billing.transfer_confirmation), and meanwhile its amount is held, not the treasury:
transfers to the other clinics go ahead out of what is left. Only another transfer to the same
clinic waits, as two alike could not be told apart on Toronet.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.security.encryption import decode_secret, decode_json_secret, encrypt_json_secret, hash_lookup
from app.infrastructure.providers.toroforge.exceptions import ToroForgeError, ToroForgeValidationError
from app.services.billing.money import coerce_amount_decimal, to_amount_minor, to_provider_amount_string, MAX_MINOR
from app.services.external_operations import ExternalOperations, ReconciliationRequired, DefinitiveRejection, RequestNotSent
from app.services.audit_logs import FUMISYNC, Actor, money, person_by_id, record_event
from app.services.billing import transfer_notices
from app.services.errors import Conflict
from app.infrastructure import line_queue
from app.infrastructure.providers.toroforge.wallet_transfer_client import ToroForgeWalletTransferClient
from app.models.entities import LedgerDirection, LedgerEntryType, LedgerStatus, PaymentProvider, RegisteredClinics, Wallet, WalletLedgerEntry, WalletStatus, WalletTransfer, WalletTransferStatus, WalletType

logger = logging.getLogger(__name__)
from app.infrastructure.cache.toroforge_billing_cache import invalidate_billing_scope

# ToroForge did not answer: the worker first asks Toronet this long after it was sent.
FIRST_CHECK_AFTER = timedelta(minutes=1)
CONFIRMING = ("ToroForge has not confirmed this transfer yet. We are checking with it and will tell you when it "
              "arrives; its amount stays set aside in the treasury until then.")
# A transfer ToroForge shows was not made, found made after all (transfer_confirmation.watch_late).
ARRIVED_LATE_STAGE = "provider_transfer_arrived_late"


class TransferStillConfirming(Conflict):
    """Another transfer to this clinic is still being confirmed with ToroForge (HTTP 409)."""

class ToroForgeWalletTransferService:
    def __init__(
            self,
            db: AsyncSession,
            transfer_client: ToroForgeWalletTransferClient
    ) -> None:
        
        self.db = db
        self.operations = ExternalOperations(db)
        self.transfer_client = transfer_client 

    
    async def transfer_from_dso_to_clinic(
            self,
            *,
            dso_id: UUID,
            clinic_id: UUID,
            amount: str,
            currency:str,
            idempotency_key:str,
            initiated_by_user_id: UUID

    ) -> dict[str, Any]:
        
        normalized_idempotency_key = idempotency_key.strip()
        if not normalized_idempotency_key:
            raise ToroForgeValidationError("Idempotency-Key is required")
        
        normalized_currency = currency.strip().upper()
        if normalized_currency != "USD":
            raise ToroForgeValidationError("Unsupported transfer currency")
        amount_decimal = coerce_amount_decimal(amount)
        amount_minor = to_amount_minor(
            amount = amount_decimal,
            currency = normalized_currency
        )
        provider_amount = to_provider_amount_string(
            amount=amount_decimal,
            currency=normalized_currency
        )

        clinic = (
            await self.db.scalar(select(RegisteredClinics)
            .filter(RegisteredClinics.id == clinic_id).limit(1))
        )

        if not clinic:
            raise ToroForgeValidationError("Clinic not found")
        
        if clinic.dso_id != dso_id:
            raise ToroForgeValidationError(
                "Clinic does not belong to this DSO"
            )
        
        sender_wallet = (
            await self.db.scalar(select(Wallet)
            .filter(
                Wallet.dso_id == dso_id,
                Wallet.wallet_type == WalletType.DSO_TREASURY,
            )
            .with_for_update().execution_options(populate_existing=True).limit(1))
        )

        if not sender_wallet:
            raise ToroForgeValidationError("DSO treasury wallet not found")
        
        receiver_wallet = (
            await self.db.scalar(select(Wallet)
            .filter(
                Wallet.clinic_id == clinic_id,
                Wallet.wallet_type == WalletType.CLINIC,
            )
            .with_for_update().execution_options(populate_existing=True).limit(1))
        )

        if not receiver_wallet:
            raise ToroForgeValidationError("Clinic wallet not found")
        
        scoped_key = f"transfer:{dso_id}:{hash_lookup(normalized_idempotency_key)}"
        existing_transfer = await self.db.scalar(select(WalletTransfer).filter(
            WalletTransfer.idempotency_key.in_([scoped_key, normalized_idempotency_key]),
            WalletTransfer.from_wallet_id == sender_wallet.id,
        ).limit(1))
        if existing_transfer:
            if (existing_transfer.from_wallet_id != sender_wallet.id
                or existing_transfer.to_wallet_id != receiver_wallet.id
                or existing_transfer.amount_minor != amount_minor
                or existing_transfer.currency != normalized_currency):
                raise ToroForgeValidationError("Idempotency key conflicts with an existing transfer")
            if existing_transfer.status == WalletTransferStatus.PENDING:
                operation = await self.operations.get(f"wallet-transfer:{existing_transfer.id}")
                if operation and operation.state == "succeeded":
                    return await self.post_confirmed_transfer(existing_transfer.id, decode_json_secret(operation.result_encrypted), reused=True)
                return {**self.transfer_result(existing_transfer, reused=True), "message": CONFIRMING}
            return self.transfer_result(existing_transfer, reused=True)

        # Its transfers still being confirmed hold their amounts; the treasury is never blocked.
        self.validate_transfer_wallets(
            sender_wallet=sender_wallet, receiver_wallet=receiver_wallet,
            dso_id=dso_id, clinic_id=clinic_id,
            currency=normalized_currency, amount_minor=amount_minor,
            held_minor=await self.held_minor(sender_wallet.id),
        )
        waiting = await self.db.scalar(select(WalletTransfer).filter(
            WalletTransfer.from_wallet_id == sender_wallet.id,
            WalletTransfer.to_wallet_id == receiver_wallet.id,
            WalletTransfer.status == WalletTransferStatus.PENDING,
        ).limit(1))
        if waiting:
            # On Toronet a transfer is only "from, to, amount, time": two to the same clinic could
            # not be told apart, so the second waits for the first to be settled.
            name = clinic.clinic_name
            raise TransferStillConfirming(
                f"Your {money(waiting.amount_minor, waiting.currency)} to {name} is still being confirmed with "
                f"ToroForge. You can send to {name} again once it is settled; your other clinics are not affected.")

        sender_password = decode_secret(sender_wallet.external_wallet_password_encrypted)
        if not sender_password:
            raise ToroForgeValidationError(
                "DSO treasury wallet does not have an issued password"
            )

        sender_address = sender_wallet.external_wallet_address
        if not sender_address:
            raise ToroForgeValidationError(
                "DSO treasury wallet has no ToroForge address"
            )

        receiver_address = receiver_wallet.external_wallet_address
        if not receiver_address:
            raise ToroForgeValidationError(
                "Clinic wallet has no ToroForge address"
            )

        transfer = WalletTransfer(
            id=uuid4(),
            from_wallet_id=sender_wallet.id,
            to_wallet_id=receiver_wallet.id,
            initiated_by_user_id=initiated_by_user_id,
            amount_minor=amount_minor,
            currency=normalized_currency,
            status=WalletTransferStatus.PENDING,
            external_transaction_id=None,
            idempotency_key=scoped_key,
            completed_at=None,
            failure_reason=None,
        )

        transfer_id = transfer.id  # still readable after a rollback expires the row
        operation_key = f"wallet-transfer:{transfer_id}"
        # The journal's intent is saved in the same commit as the transfer and its ledger entries,
        # so a pending transfer always has the entry the recovery tool finds and settles it by. Its
        # resource is the receiving wallet: the journal (and its unique index) then allow one
        # unknown transfer per clinic, the rule above, never one per treasury (owner, 2026-12-09).
        intent = await self.operations.prepare(
            key=operation_key, resource_id=receiver_wallet.id, action="wallet_transfer",
            request={"to": receiver_wallet.id, "amount_minor": amount_minor, "currency": normalized_currency})
        self.db.add(transfer)

        transaction_group_id = uuid4()


        sender_ledger = WalletLedgerEntry(
            wallet_id=sender_wallet.id,
            counterparty_wallet_id=receiver_wallet.id,
            transaction_group_id=transaction_group_id,
            entry_type=LedgerEntryType.TRANSFER_OUT,
            direction=LedgerDirection.DEBIT,
            status=LedgerStatus.PENDING,
            amount_minor=amount_minor,
            currency=normalized_currency,
            balance_after_minor=None,
            provider=PaymentProvider.TOROFORGE,
            external_transaction_id=None,
            reference_type="wallet_transfer",
            reference_id=str(transfer.id),
            idempotency_key=f"{scoped_key}:ledger:debit",
            details={
                "stage": "pending_provider_transfer",
                "from_wallet_id": str(sender_wallet.id),
                "to_wallet_id": str(receiver_wallet.id),
                "provider_amount": provider_amount,
            },
            posted_at=None,
            failure_reason=None,
        )


        receiver_ledger = WalletLedgerEntry(
            wallet_id=receiver_wallet.id,
            counterparty_wallet_id=sender_wallet.id,
            transaction_group_id=transaction_group_id,
            entry_type=LedgerEntryType.TRANSFER_IN,
            direction=LedgerDirection.CREDIT,
            status=LedgerStatus.PENDING,
            amount_minor=amount_minor,
            currency=normalized_currency,
            balance_after_minor=None,
            provider=PaymentProvider.TOROFORGE,
            external_transaction_id=None,
            reference_type="wallet_transfer",
            reference_id=str(transfer.id),
            idempotency_key=f"{scoped_key}:ledger:credit",
            details={
                "stage": "pending_provider_transfer",
                "from_wallet_id": str(sender_wallet.id),
                "to_wallet_id": str(receiver_wallet.id),
                "provider_amount": provider_amount,
            },
            posted_at=None,
            failure_reason=None,
        )

        self.db.add(sender_ledger)
        self.db.add(receiver_ledger)

        await self.record_transfer_event(transfer, "transfer_sent")
        try:
            await self.db.commit()  # the transfer, both pending ledger entries and the journal's intent
        except IntegrityError as exc:
            await self.db.rollback()
            raise ReconciliationRequired("Concurrent transfer request; reload the existing operation") from exc

        async def send():
            result = await self.transfer_client.make_inter_wallet_transfer(
                sender_address=sender_address, sender_password=sender_password,
                receiver_address=receiver_address, amount=provider_amount,
                currency=normalized_currency,
            )
            if result.get("result") is not True or not self.extract_transfer_txid(result):
                raise ReconciliationRequired("Transfer response lacks a confirmed transaction reference")
            return result

        try:
            response = await self.operations.send(operation_key, intent, send)
            return await self.post_confirmed_transfer(transfer_id, response, reused=False)
        except DefinitiveRejection:
            await self.db.rollback()
            await self.mark_transfer_failed_safely(transfer_id=transfer_id, reason="Provider explicitly rejected transfer")
            raise
        except RequestNotSent:
            # Nothing reached ToroForge, so no money moved: close it, and a new transfer can go at once.
            await self.db.rollback()
            await self.mark_transfer_failed_safely(transfer_id=transfer_id,
                                                   reason="ToroForge could not be reached; nothing was sent")
            raise
        except Exception:
            await self.db.rollback()
            # ToroForge's answer is unknown: the money may have moved. The pending transfer and its
            # intent stay, holding the amount; it is never sent again from here. The worker finds
            # out from Toronet, and the DSO is told.
            logger.warning("ToroForge did not confirm the transfer; checking with Toronet",
                           extra={"wallet_transfer_id": str(transfer_id)}, exc_info=True)
            return await self.confirming(transfer_id)

    async def confirming(self, transfer_id: UUID) -> dict[str, Any]:
        """The answer when ToroForge's is unknown: pending, being confirmed. Books the worker's first
        check (transfer_confirmation); the recovery sweep finds it should Redis lose the ring."""
        transfer = await self.db.scalar(select(WalletTransfer).filter(WalletTransfer.id == transfer_id)
                                        .with_for_update().execution_options(populate_existing=True).limit(1))
        if transfer is not None and transfer.status == WalletTransferStatus.PENDING and transfer.next_check_at is None:
            transfer.next_check_at = self.utcnow() + FIRST_CHECK_AFTER
            await self.db.commit()
            await line_queue.ring_transfer_check(transfer.id, at=transfer.next_check_at)
            await self.drop_pages(transfer)  # the treasury's page shows the amount set aside
        if transfer is None or transfer.status != WalletTransferStatus.PENDING:
            raise ReconciliationRequired("The transfer's outcome requires reconciliation")
        return {**self.transfer_result(transfer, reused=False), "message": CONFIRMING}

    async def drop_pages(self, transfer: WalletTransfer) -> None:
        sender = await self.db.get(Wallet, transfer.from_wallet_id)
        receiver = await self.db.get(Wallet, transfer.to_wallet_id)
        await invalidate_billing_scope(clinic_id=receiver.clinic_id if receiver else None,
                                       dso_id=sender.dso_id if sender else None)

    async def held_minor(self, wallet_id: UUID) -> int:
        """What the wallet's transfers still being confirmed hold: they may have moved on Toronet."""
        return int(await self.db.scalar(select(func.coalesce(func.sum(WalletTransfer.amount_minor), 0)).where(
            WalletTransfer.from_wallet_id == wallet_id,
            WalletTransfer.status == WalletTransferStatus.PENDING)) or 0)

    async def record_transfer_event(self, transfer: WalletTransfer, action: str, *, reason: str | None = None,
                                    by: Actor | None = None) -> None:
        """One row when it is sent ("Sending ..."), one more when it arrives or fails; in the DSO's log
        only. The DSO's log shows who sent how much to which clinic; the clinic's wallet ledger
        already shows what reached it. Named after the person who sent it; `by` when FumiSync or
        our team settled it."""
        receiver = await self.db.get(Wallet, transfer.to_wallet_id)
        name = await self.db.scalar(select(RegisteredClinics.clinic_name).where(RegisteredClinics.id == receiver.clinic_id))
        amount = money(transfer.amount_minor, transfer.currency)
        summary = {"transfer_sent": f"Sending {amount} to {name}",
                   "transfer_completed": f"{amount} reached {name}",
                   "transfer_arrived_late": f"{amount} reached {name} after it was marked not sent",
                   "transfer_failed": f"Sending {amount} to {name} failed: {reason}"}[action]
        record_event(self.db, by=by or await person_by_id(self.db, transfer.initiated_by_user_id), action=action,
                     category="money", status="failed" if action == "transfer_failed" else "success", summary=summary,
                     target=name, dso_id=receiver.dso_id, entity_type="wallet_transfer",
                     entity_id=transfer.id)

    def transfer_result(self, transfer, *, reused):
        return {"wallet_transfer_id": str(transfer.id), "status": transfer.status.value,
                "external_transaction_id": transfer.external_transaction_id,
                "amount_minor": transfer.amount_minor, "currency": transfer.currency, "reused": reused}

    async def post_confirmed_transfer(self, transfer_id, response, *, reused, by: Actor = FUMISYNC):
        try:
            transfer = await self.db.scalar(select(WalletTransfer).filter(WalletTransfer.id == transfer_id).with_for_update().execution_options(populate_existing=True).limit(1))
            if not transfer:
                raise ToroForgeValidationError("Transfer not found")
            if transfer.status == WalletTransferStatus.COMPLETED:
                return self.transfer_result(transfer, reused=True)
            if transfer.status != WalletTransferStatus.PENDING:
                raise ReconciliationRequired("Transfer is not pending")
            operation_key = f"wallet-transfer:{transfer.id}"
            operation = await self.operations.get(operation_key)
            if not operation or operation.state != "succeeded":
                raise ReconciliationRequired("Transfer has no durably confirmed provider result")
            # ToroForge's completion contract for transfers, as for deposits: result=true with a
            # TX_ID means the money moved (confirmed by the project owner, 10 November 2026).
            external_id = self.extract_transfer_txid(response)
            if not external_id or response.get("result") is not True:
                raise ReconciliationRequired("Transfer confirmation requires reconciliation")
            wallets = (await self.db.scalars(select(Wallet).filter(Wallet.id.in_([transfer.from_wallet_id, transfer.to_wallet_id])).order_by(Wallet.id).with_for_update().execution_options(populate_existing=True))).all()
            by_id = {wallet.id: wallet for wallet in wallets}
            sender, receiver = by_id[transfer.from_wallet_id], by_id[transfer.to_wallet_id]
            new_sender = sender.cached_balance_minor - transfer.amount_minor
            new_receiver = receiver.cached_balance_minor + transfer.amount_minor
            if new_sender < 0 or new_receiver > MAX_MINOR:
                raise ReconciliationRequired("Transfer balance requires reconciliation")
            ledgers = (await self.db.scalars(select(WalletLedgerEntry).filter(
                WalletLedgerEntry.reference_type == "wallet_transfer",
                WalletLedgerEntry.reference_id == str(transfer.id),
            ).with_for_update().execution_options(populate_existing=True))).all()
            expected = {(sender.id, LedgerDirection.DEBIT), (receiver.id, LedgerDirection.CREDIT)}
            if (len(ledgers) != 2
                or {(entry.wallet_id, entry.direction) for entry in ledgers} != expected
                or any(entry.status != LedgerStatus.PENDING or entry.amount_minor != transfer.amount_minor
                       or entry.currency != transfer.currency for entry in ledgers)
                or ledgers[0].transaction_group_id != ledgers[1].transaction_group_id):
                raise ReconciliationRequired("Transfer ledger pair requires reconciliation")
            now = self.utcnow()
            transfer.status = WalletTransferStatus.COMPLETED
            transfer.completed_at = now
            transfer.external_transaction_id = external_id
            transfer.failure_reason = None
            sender.cached_balance_minor, receiver.cached_balance_minor = new_sender, new_receiver
            sender.last_balance_sync_at = receiver.last_balance_sync_at = now
            for ledger in ledgers:
                ledger.status = LedgerStatus.POSTED
                ledger.posted_at = now
                ledger.external_transaction_id = external_id
                ledger.balance_after_minor = new_sender if ledger.wallet_id == sender.id else new_receiver
                ledger.details = {**(ledger.details or {}), "stage": "provider_transfer_completed",
                                  "provider_response_encrypted": encrypt_json_secret(response)}
            await self.operations.mark_applied(operation_key)
            await self.record_transfer_event(transfer, "transfer_completed", by=by)
            await transfer_notices.tell_clinic(self.db, transfer, receiver)  # the clinic's team, in the bell
            await self.db.commit()
            await invalidate_billing_scope(clinic_id=receiver.clinic_id, dso_id=sender.dso_id)
            debit = next(entry for entry in ledgers if entry.wallet_id == sender.id)
            credit = next(entry for entry in ledgers if entry.wallet_id == receiver.id)
            return {**self.transfer_result(transfer, reused=reused),
                    "sender_ledger_entry_id": str(debit.id), "receiver_ledger_entry_id": str(credit.id),
                    "from_wallet_id": str(sender.id), "to_wallet_id": str(receiver.id),
                    "sender_new_cached_balance_minor": new_sender, "receiver_new_cached_balance_minor": new_receiver,
                    "provider_response": response}
        except Exception:
            await self.db.rollback()
            raise

    def validate_transfer_wallets(
        self,
        *,
        sender_wallet: Wallet,
        receiver_wallet: Wallet,
        dso_id: UUID,
        clinic_id: UUID,
        currency: str,
        amount_minor: int,
        held_minor: int = 0,
    ) -> None:
        if sender_wallet.wallet_type != WalletType.DSO_TREASURY:
            raise ToroForgeValidationError(
                "Only a DSO treasury wallet can initiate transfers"
            )

        if receiver_wallet.wallet_type != WalletType.CLINIC:
            raise ToroForgeValidationError(
                "Transfers can only be sent to clinic wallets"
            )

        if sender_wallet.dso_id != dso_id:
            raise ToroForgeValidationError(
                "Sender wallet does not belong to this DSO"
            )

        if receiver_wallet.clinic_id != clinic_id:
            raise ToroForgeValidationError(
                "Receiver wallet does not belong to this clinic"
            )

        if receiver_wallet.dso_id and receiver_wallet.dso_id != dso_id:
            raise ToroForgeValidationError(
                "Receiver clinic wallet does not belong to this DSO"
            )

        if sender_wallet.status != WalletStatus.ACTIVE:
            raise ToroForgeValidationError("DSO treasury wallet is not active")

        if receiver_wallet.status != WalletStatus.ACTIVE:
            raise ToroForgeValidationError("Clinic wallet is not active")

        if not sender_wallet.external_wallet_address:
            raise ToroForgeValidationError(
                "DSO treasury wallet has no ToroForge address"
            )

        if not receiver_wallet.external_wallet_address:
            raise ToroForgeValidationError(
                "Clinic wallet has no ToroForge address"
            )

        if not sender_wallet.external_wallet_password_encrypted:
            raise ToroForgeValidationError(
                "DSO treasury wallet has no encrypted password"
            )

        if sender_wallet.currency.strip().upper() != currency:
            raise ToroForgeValidationError(
                "DSO treasury wallet currency does not match transfer currency"
            )

        if receiver_wallet.currency.strip().upper() != currency:
            raise ToroForgeValidationError(
                "Clinic wallet currency does not match transfer currency"
            )

        if sender_wallet.cached_balance_minor - held_minor < amount_minor:
            if held_minor:
                available = max(sender_wallet.cached_balance_minor - held_minor, 0)
                raise ToroForgeValidationError(
                    f"Insufficient balance: the treasury has {money(available, currency)} available; "
                    f"{money(held_minor, currency)} is set aside for transfers still being confirmed with ToroForge"
                )
            raise ToroForgeValidationError(
                "DSO treasury wallet has insufficient cached balance"
            )

    
    def extract_transfer_txid(self, payload: dict[str, Any]) -> str | None:
        records = payload.get("data")
           
        if not isinstance(records, list) or not records:
            return None

        first_record = records[0]

        if not isinstance(first_record, dict):
            return None

        txid = first_record.get("TX_ID")

        if txid is None:
            return None

        normalized_txid = str(txid).strip()

        return normalized_txid or None
    


    
    async def mark_transfer_failed_safely(
        self,
        *,
        transfer_id: UUID,
        reason: str,
    ) -> None:
        
        try:
            transfer = (
                await self.db.scalar(select(WalletTransfer)
                .filter(WalletTransfer.id == transfer_id).limit(1))
            )

            if not transfer:
                return

            if transfer.status == WalletTransferStatus.COMPLETED:
                return

            transfer.status = WalletTransferStatus.FAILED
            transfer.failure_reason = reason

            ledgers = (
                (await self.db.scalars(select(WalletLedgerEntry)
                .filter(
                    WalletLedgerEntry.reference_type == "wallet_transfer",
                    WalletLedgerEntry.reference_id == str(transfer.id),
                ))).all()
            )

            for ledger in ledgers:
                if ledger.status != LedgerStatus.POSTED:
                    ledger.status = LedgerStatus.FAILED
                    ledger.failure_reason = reason
                    ledger.details = {
                        **(ledger.details or {}),
                        "stage": "provider_transfer_failed",
                        "failure_reason": reason,
                    }
            await self.record_transfer_event(transfer, "transfer_failed", reason=reason)

            await self.db.commit()
            await self.drop_pages(transfer)  # its amount is no longer set aside

        except SQLAlchemyError:
            await self.db.rollback()
            logger.exception(
                "Failed to mark wallet transfer as failed",
                extra={"wallet_transfer_id": str(transfer_id)},
            )

    async def post_late_arrival(self, transfer_id: UUID, txid: str, *, evidence: str) -> dict[str, Any]:
        """A transfer closed as not sent, found made on Toronet after all (transfer_confirmation):
        posted now, as it really moved, with its TX_ID. Commits. Raises ReconciliationRequired when
        our records cannot take it as it is (a person checks)."""
        try:
            transfer = await self.db.scalar(select(WalletTransfer).filter(WalletTransfer.id == transfer_id)
                                            .with_for_update().execution_options(populate_existing=True).limit(1))
            if transfer is None or transfer.status != WalletTransferStatus.FAILED:
                raise ReconciliationRequired("Only a transfer closed as not sent can arrive late")
            wallets = (await self.db.scalars(select(Wallet).filter(Wallet.id.in_([transfer.from_wallet_id, transfer.to_wallet_id]))
                                             .order_by(Wallet.id).with_for_update().execution_options(populate_existing=True))).all()
            by_id = {wallet.id: wallet for wallet in wallets}
            sender, receiver = by_id[transfer.from_wallet_id], by_id[transfer.to_wallet_id]
            new_sender = sender.cached_balance_minor - transfer.amount_minor
            new_receiver = receiver.cached_balance_minor + transfer.amount_minor
            if new_sender < 0 or new_receiver > MAX_MINOR:
                raise ReconciliationRequired("The late transfer does not fit the recorded balances")
            ledgers = (await self.db.scalars(select(WalletLedgerEntry).filter(
                WalletLedgerEntry.reference_type == "wallet_transfer",
                WalletLedgerEntry.reference_id == str(transfer.id),
            ).with_for_update().execution_options(populate_existing=True))).all()
            if (len(ledgers) != 2
                    or {(entry.wallet_id, entry.direction) for entry in ledgers}
                    != {(sender.id, LedgerDirection.DEBIT), (receiver.id, LedgerDirection.CREDIT)}
                    or any(entry.status != LedgerStatus.FAILED for entry in ledgers)):
                raise ReconciliationRequired("The late transfer's ledger pair requires reconciliation")
            now = self.utcnow()
            transfer.status = WalletTransferStatus.COMPLETED
            transfer.completed_at = now
            transfer.external_transaction_id = txid
            transfer.failure_reason = None  # it was sent after all; the audit log keeps the story
            sender.cached_balance_minor, receiver.cached_balance_minor = new_sender, new_receiver
            sender.last_balance_sync_at = receiver.last_balance_sync_at = now
            for ledger in ledgers:
                ledger.status = LedgerStatus.POSTED
                ledger.posted_at = now
                ledger.external_transaction_id = txid
                ledger.failure_reason = None
                ledger.balance_after_minor = new_sender if ledger.wallet_id == sender.id else new_receiver
                ledger.details = {**(ledger.details or {}), "stage": ARRIVED_LATE_STAGE, "evidence": evidence}
            await self.record_transfer_event(transfer, "transfer_arrived_late", by=FUMISYNC)
            await transfer_notices.tell_clinic(self.db, transfer, receiver)  # the clinic's team, in the bell
            await self.db.commit()
            await invalidate_billing_scope(clinic_id=receiver.clinic_id, dso_id=sender.dso_id)
            return {**self.transfer_result(transfer, reused=False),
                    "sender_new_cached_balance_minor": new_sender, "receiver_new_cached_balance_minor": new_receiver}
        except Exception:
            await self.db.rollback()
            raise

    def utcnow(self) -> datetime:
        return datetime.now(timezone.utc)











