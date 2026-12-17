from __future__ import annotations
import logging 
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from app.infrastructure.providers.toroforge.exceptions import ToroForgeError, ToroForgeValidationError
from app.infrastructure.providers.toroforge.payment_client import ToroForgePaymentClient
from app.models.entities import LedgerDirection, LedgerEntryType, LedgerStatus, PaymentProvider, PaymentTransaction, PaymentTransactionStatus, Wallet, WalletLedgerEntry, WalletStatus
from app.infrastructure import line_queue
from app.services.billing import funding_receipts, toroforge_records
from app.services.billing.funding_fees import asked_minor, funding_fee
from app.services.billing.money import coerce_amount_decimal, currency_decimals, to_amount_minor, to_provider_amount_string
from app.services.billing.project_wallet import pay_to_address

logger = logging.getLogger(__name__)
from app.infrastructure.cache.toroforge_billing_cache import invalidate_billing_scope
from app.services.external_operations import request_fingerprint, ExternalOperations, DefinitiveRejection, ReconciliationRequired, RequestNotSent
from app.security.encryption import hash_lookup, encrypt_json_secret, decode_json_secret
from app.services.billing.money import MAX_MINOR
from app.services.audit_logs import Actor, money, money_log, record_audit, record_event, wallet_label


NO_ID_REASON = "ToroForge did not return the payment's transaction ID"
# Toronet's history of the project wallet, newest first: the client's first read (its default
# count), then deeper reads while a full one does not hold the payment (review, 2026-12-16).
FIRST_HISTORY_READ = 100
DEEPER_HISTORY_READS = (1_000, 10_000)


class StartWithoutId(ToroForgeError):
    """ToroForge answered a payment's start without its id. It gives one whenever it takes a
    payment (owner, 2026-12-10), so it did not: the start is failed at once, its link never shown.
    Not a ToroForgeValidationError: the API answers 502, ToroForge's fault and not the form's."""


def returning_to(url: str, payment_id: UUID, **more: str) -> str:
    """The page ToroForge's checkout sends the payer back to, naming this payment ("payment=<id>"),
    so the page works on the payment it came from: someone with two top-ups open never checks, or
    cancels, the other one. more: other parameters it must carry (the cancel link's key). The
    link's other parameters are kept; one of these names it had is replaced."""
    ours = {"payment": str(payment_id), **more}
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key not in ours]
    return urlunsplit(parts._replace(query=urlencode([*query, *ours.items()])))


def cancel_key(payment_id: UUID) -> str:
    """The key in a top-up's cancel link (owner, 2026-12-12). ToroForge brings the payer back to
    FumiSync's cancel page in a new tab, which may not be logged in, so the page cancels with this
    key instead of a login (top_up_confirmation.cancel_by_link). It is a keyed hash of the payment's
    id: only FumiSync can make it, each top-up has its own, and nothing needs storing. Only the
    payer's checkout page holds the link, and all it can do is close a top-up nobody paid."""
    return hash_lookup(f"top-up cancel link:{payment_id}")[:32]


class ToroForgeFundingService:
    def __init__(
            self,
            db: AsyncSession,
            payment_client: ToroForgePaymentClient
    ) -> None:
        
        self.db = db
        self.payment_client = payment_client
        self.operations = ExternalOperations(db)


    async def initialize_wallet_funding(
        self,
        *,
        wallet_id: UUID,
        request_id: str,
        amount: str,
        currency: str,
        payment_type: str,
        success_url: str,
        cancel_url: str,
        token: str | None = None,
        payer_name: str | None = None,
        payer_address: str | None = None,
        payer_city: str | None = None,
        payer_state: str | None = None,
        payer_country: str | None = None,
        payer_zipcode: str | None = None,
        payer_phone: str | None = None,
        description: str | None = None,
        started_by: Actor,
        ) -> dict[str, Any]:
        """started_by: who asked, for the wallet's audit log (and the DSO's, for a DSO clinic's wallet)."""
        
        request_id = request_id.strip()
                
        if not request_id:
            raise ToroForgeValidationError("request_id is required")

        normalized_currency = currency.strip().upper()
        normalized_token = token.strip().upper() if token and token.strip() else None
        normalized_payment_type = payment_type.strip().lower()
        amount_decimal = coerce_amount_decimal(amount)
        amount_minor = to_amount_minor(
            amount=amount_decimal,
            currency=normalized_currency,
        )


        if normalized_payment_type not in {"card", "bank"}:
            raise ToroForgeValidationError("Unsupported payment type")
        
        wallet = await self.db.scalar(select(Wallet).filter(Wallet.id == wallet_id).with_for_update().execution_options(populate_existing=True).limit(1))
        if not wallet:
            raise ToroForgeValidationError("Wallet not found")
        
        if  wallet.status  != WalletStatus.ACTIVE:
            raise ToroForgeValidationError("Wallet must be active before funding")
        
        if normalized_currency != wallet.currency.strip().upper() or normalized_currency not in {"USD", "NGN"}:
            raise ToroForgeValidationError("Funding currency must match the wallet and support verification")

        # FumiSync's fee, paid on top (funding_fees). The payer is charged the amount and the fee as
        # one payment into FumiSync's project wallet, so the fee lands there with the rest; the
        # wallet's balance in our ledger gets the amount only.
        fee = funding_fee(payment_type=normalized_payment_type, amount_minor=amount_minor,
                          currency=normalized_currency)
        paid_to = pay_to_address()
        provider_amount = to_provider_amount_string(
            amount=Decimal(amount_minor + fee.fee_minor) / 10 ** currency_decimals(normalized_currency),
            currency=normalized_currency,
        )

        
        idempotency_key = f"funding:{wallet_id}:{hash_lookup(request_id)}"
        ledger_idempotency_key = f"funding-ledger:{wallet_id}:{hash_lookup(request_id)}"
        fingerprint = request_fingerprint(dict(wallet_id=wallet_id, amount_minor=amount_minor,
            currency=normalized_currency, token=normalized_token, payment_type=normalized_payment_type,
            success_url=success_url, cancel_url=cancel_url, payer_name=payer_name, payer_address=payer_address,
            payer_city=payer_city, payer_state=payer_state, payer_country=payer_country,
            payer_zipcode=payer_zipcode, payer_phone=payer_phone, description=description))

        log_ctx = {
             "wallet_id": str(wallet.id),
            "clinic_id": str(wallet.clinic_id) if wallet.clinic_id else None,
            "dso_id": str(wallet.dso_id) if wallet.dso_id else None,
            "request_id": request_id,
            "idempotency_key": idempotency_key,
            "amount_minor": amount_minor,
            "currency": normalized_currency,
            "payment_type": normalized_payment_type
        }
        
        logger.info("ToroForge funding initialization requested", extra=log_ctx)

        existing_payment = (
            await self.db.scalar(select(PaymentTransaction).filter(
                PaymentTransaction.wallet_id == wallet_id,
                or_(PaymentTransaction.idempotency_key == idempotency_key,
                    PaymentTransaction.idempotency_key == self.build_funding_idempotency_key(request_id)),
            ).limit(1))
        )

        if existing_payment:
            if (existing_payment.wallet_id != wallet_id or existing_payment.amount_minor != amount_minor
                or existing_payment.currency != normalized_currency
                or (existing_payment.details or {}).get("request_fingerprint") != fingerprint):
                raise ToroForgeValidationError("Idempotency key conflicts with an existing funding request")
            existing_ledger = await self.get_ledger_for_payment(existing_payment.id)

            logger.info(
                "ToroForge funding initialization reused existing payment transaction",
                extra={
                    **log_ctx,
                    "payment_transaction_id": str(existing_payment.id),
                    "existing_status": existing_payment.status.value,
                },
            )

            existing_details = existing_payment.details or {}

            return {
                "payment_transaction_id": str(existing_payment.id),
                "ledger_entry_id": str(existing_ledger.id) if existing_ledger else None,
                "status": existing_payment.status.value,
                "external_payment_id": existing_payment.external_payment_id,
                "provider_response": self.extract_provider_response(existing_details),
                **self.amounts(existing_payment),
            }

        unresolved = await self.db.scalar(select(PaymentTransaction).filter(
            PaymentTransaction.wallet_id == wallet_id,
            PaymentTransaction.status == PaymentTransactionStatus.PENDING,
            PaymentTransaction.external_payment_id.is_(None),
        ).limit(1))
        if unresolved:
            raise ReconciliationRequired("A funding initialization requires reconciliation before another request")

        payment = PaymentTransaction(
            id=uuid4(),
            dso_id = wallet.dso_id or None,
            clinic_id = wallet.clinic_id or None,
            wallet_id=wallet.id,
            subscription_id=None,
            provider= PaymentProvider.TOROFORGE,
            purpose="wallet_funding",
            amount_minor = amount_minor,
            fee_minor = fee.fee_minor,
            started_by_user_id = started_by.user_id,  # who gets the receipt (funding_receipts)
            currency = normalized_currency,
            external_payment_id = None,
            status = PaymentTransactionStatus.PENDING,
            idempotency_key= idempotency_key,
            failure_reason = None,
            details={
                "stage": "local_pending_created",
                "request_fingerprint": fingerprint,
                "request_id": request_id,
                "paid_to": paid_to,  # checked against ToroForge's record of the payment
                "payment_type": normalized_payment_type,
                "provider_amount": provider_amount,
            },
            succeeded_at = None,
            failed_at = None
        )
        self.db.add(payment)

        pending_ledger = WalletLedgerEntry(
            wallet_id = wallet.id,
            counterparty_wallet_id = None,
            entry_type = LedgerEntryType.TOP_UP,
            direction=  LedgerDirection.CREDIT,
            status=LedgerStatus.PENDING,
            amount_minor = amount_minor,
            currency=  normalized_currency,
            balance_after_minor= None,
            provider = PaymentProvider.TOROFORGE,
            external_transaction_id = None,
            reference_type= "payment_transaction",
            reference_id= str(payment.id),
            idempotency_key = ledger_idempotency_key,
            details={
                "stage": "pending_provider_payment",
                "request_id": request_id,
                "payment_transaction_id": str(payment.id),
                "provider_amount": provider_amount,
            },
            posted_at = None,
            failure_reason=None,
        )

        self.db.add(pending_ledger)

        await self.commit_and_refresh(
            payment,
            pending_ledger,
            action= "creating local [ending funding records",
            log_ctx= log_ctx,
            duplicate_error_message="Funding request already exist forn this request_id"
        )

        logger.info(
            "ToroForge local pending payment and ledger created",
            extra={
                **log_ctx,
                "payment_transaction_id": str(payment.id),
                "ledger_entry_id": str(pending_ledger.id),
            },
        )

        try:
            logger.info(
                "ToroForge paymentinitialize started",
                extra={**log_ctx, "payment_transaction_id": str(payment.id)},
            )

            provider_response = await self.payment_client.initialize_payment(
                admin=self.payment_client.client.config.admin,
                adminpwd=self.payment_client.client.config.adminpwd,
                currency=normalized_currency,
                token=normalized_token,
                address=paid_to,
                amount=provider_amount,
                success_url=returning_to(success_url, payment.id),
                cancel_url=returning_to(cancel_url, payment.id, key=cancel_key(payment.id)),
                payment_type=normalized_payment_type,
                payer_name=payer_name,
                payer_address=payer_address,
                payer_city=payer_city,
                payer_state=payer_state,
                payer_country=payer_country,
                payer_zipcode=payer_zipcode,
                payer_phone=payer_phone,
                description=description
            )
            if not toroforge_records.start_txid(provider_response):
                raise StartWithoutId(f"{NO_ID_REASON}, so the payment was not started. Nothing was charged; "
                                     f"try again.")



        except Exception as exc:
            # Anything but an answer with its id fails the start at once, so the wallet can start
            # another (owner, 2026-12-10). Even if ToroForge made the payment before its answer was
            # lost (a timeout, a dropped connection), its checkout link never reached anyone, so
            # nobody can pay it. Only a start cut off with no answer at all (the API restarting
            # mid-call) stays pending, for the stuck-actions check.
            not_sent, no_id = isinstance(exc, RequestNotSent), isinstance(exc, StartWithoutId)
            payment.status = PaymentTransactionStatus.FAILED
            payment.failure_reason = ("ToroForge could not be reached; nothing was started" if not_sent
                                      else NO_ID_REASON if no_id
                                      else "Provider initialization rejected" if isinstance(exc, DefinitiveRejection)
                                      else "ToroForge did not answer, so no payment link was given")
            payment.failed_at = self.utcnow()
            payment.details = {
                **(payment.details or {}),
                "stage": "provider_initialize_failed",
                "failure_reason": payment.failure_reason,
            }

            pending_ledger.status = LedgerStatus.FAILED
            pending_ledger.failure_reason = payment.failure_reason
            amount, label = money(payment.amount_minor, payment.currency), await wallet_label(self.db, wallet)
            record_event(self.db, by=started_by, action="funding_failed", category="money", status="failed",
                         summary=f"Could not start adding {amount} to {label}: {payment.failure_reason}",
                         target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))
            pending_ledger.details = {
                **(pending_ledger.details or {}),
                "stage": "provider_initialize_failed",
                "failure_reason": payment.failure_reason
            }
          

            await self.commit_and_refresh(
                payment,
                pending_ledger,
                action="persisting failed funding initialization",
                log_ctx={**log_ctx, "payment_transaction_id": str(payment.id)},
            )

            logger.exception(
                "ToroForge funding initialization failed",
                extra={**log_ctx, "payment_transaction_id": str(payment.id)},
            )
            raise

        external_payment_id = toroforge_records.start_txid(provider_response)
        payment.external_payment_id = external_payment_id
        payment.failure_reason = None
        payment.details = {
            **(payment.details or {}),
            "stage": "provider_initialized",
            "provider_amount": provider_amount,
            "provider_response_encrypted": encrypt_json_secret(provider_response),
        }

        pending_ledger.external_transaction_id = external_payment_id
        pending_ledger.details = {
            **(pending_ledger.details or {}),
            "stage": "provider_initialized",
            "provider_response_encrypted": encrypt_json_secret(provider_response),
        }


        label = await wallet_label(self.db, wallet)
        plus_fee = f", plus a {money(fee.fee_minor, payment.currency)} fee" if fee.fee_minor else ""
        record_event(self.db, by=started_by, action="funding_started", category="money",
                     summary=f"Started adding {money(payment.amount_minor, payment.currency)} to {label}{plus_fee}",
                     target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))

        await self.commit_and_refresh(
            payment,
            pending_ledger,
            action = "saving providerfunding initialization response",
            log_ctx= {
                **log_ctx,
                "payment_transaction_id": str(payment.id),
                "external_payment_id": external_payment_id,
            }
        )

        logger.info(
            "ToroForge funding initialization completed",
            extra={
                **log_ctx,
                "payment_transaction_id": str(payment.id),
                "ledger_entry_id": str(pending_ledger.id),
                "external_payment_id": external_payment_id
            }
        )

        return {
            "payment_transaction_id": str(payment.id),
            "ledger_entry_id": str(pending_ledger.id),
            "status": payment.status.value,
            "external_payment_id": external_payment_id,
            "provider_response": provider_response,
            **self.amounts(payment),
        }


    async def verify_wallet_deposit(
            self,
            *,
            wallet_id: UUID,
            payment_transaction_id: UUID,
            txid: str,
            checked_by: Actor,
    ) -> dict[str, Any]:
        """checked_by: who asked to check the deposit, for the audit log."""
        normalized_txid =  txid.strip()

        if not normalized_txid:
            raise ToroForgeValidationError("txid is required")
        
        payment = (
            await self.db.scalar(select(PaymentTransaction)
            .filter(
                PaymentTransaction.id == payment_transaction_id,
                PaymentTransaction.wallet_id == wallet_id,
            ).limit(1))
        )

        if not payment:
         raise ToroForgeValidationError("Payment transaction not found")
        
        wallet = await self.db.scalar(select(Wallet).filter(Wallet.id == wallet_id).limit(1))

        if not wallet:
            raise ToroForgeValidationError("Wallet not found")
        
        if wallet.status != WalletStatus.ACTIVE:
            raise ToroForgeValidationError("Wallet must be active before verifying deposit")

        if payment.status == PaymentTransactionStatus.SUCCEEDED:
            # Already added (by the worker, or an earlier check): our own records answer, so the
            # payer is told the money is there even while ToroForge is down.
            return await self.already_added(payment, wallet, normalized_txid)

        # The reading ends here, so no database connection is held while ToroForge and Toronet are
        # asked (review, 2026-12-17). Adding the money starts a new transaction, and checks the
        # payment, its wallet and its ledger row again under their locks
        # (record_verified_funding_success).
        currencies_match = wallet.currency.strip().upper() == payment.currency.strip().upper()
        await self.db.commit()

        provider_response = await self.payment_client.get_payment_by_txid(
        admin=self.payment_client.client.config.admin,
        adminpwd=self.payment_client.client.config.adminpwd,
        txid=normalized_txid
        )

        # ToroForge answers "result": false even when it found the payment: its records decide.
        records = toroforge_records.records(provider_response)

        if not records:
            raise ToroForgeValidationError("Deposit transaction was not found on ToroForge")

        matched_record = self.find_matching_fiat_transaction(
            records=records,
            payment=payment,
            txid=normalized_txid,
        )

        if not matched_record:
            raise ToroForgeValidationError(
                "Deposit transaction does not match this funding request"
            )
        if not toroforge_records.paid(matched_record):
            raise ToroForgeValidationError("ToroForge says this payment has not been paid yet")
        
        if not currencies_match:
            raise ToroForgeValidationError("Wallet currency does not match payment currency")

        # ToroForge's word is not the money: Toronet must show it in the project wallet.
        line = await self.money_arrived(payment, matched_record)
        if line is None:
            raise ToroForgeValidationError(
                "ToroForge has this payment, but its money hasn't reached FumiSync's wallet yet")

        posted = await self.record_verified_funding_success(
                by=checked_by,
                payment_transaction_id=payment_transaction_id,
                provider_response={
                    **provider_response,
                    "matched_record": matched_record,
                    "toronet_line": line,
                },
            )

        return {
            **posted,
            "status": PaymentTransactionStatus.SUCCEEDED.value,
            "currency": payment.currency,
            "txid": normalized_txid,
            "provider_response": provider_response,
        }
    


    async def already_added(self, payment: PaymentTransaction, wallet: Wallet, txid: str) -> dict[str, Any]:
        """A top-up already in the wallet, as a check of it answers: from our records alone, for
        the ToroForge id it was added with and no other."""
        if (payment.external_payment_id or "").strip() != txid:
            raise ToroForgeValidationError("Deposit transaction does not match this funding request")
        ledger = await self.get_ledger_for_payment(payment.id)
        if ledger is None or ledger.status != LedgerStatus.POSTED:
            raise ReconciliationRequired("Funding ledger requires reconciliation")
        return {
            "payment_transaction_id": str(payment.id),
            "ledger_entry_id": str(ledger.id),
            "wallet_id": str(wallet.id),
            "new_cached_balance_minor": wallet.cached_balance_minor,
            "status": PaymentTransactionStatus.SUCCEEDED.value,
            "currency": payment.currency,
            "txid": txid,
            "provider_response": self.extract_provider_response(payment.details or {}),
        }


    def find_matching_fiat_transaction(
        self,
        *,
        records: list[dict[str, Any]],
        payment: PaymentTransaction,
        txid: str,
    ) -> dict[str, Any] | None:
        """ToroForge's record of this top-up: its id and currency, paid into the address the payment
        was started with (FumiSync's project wallet; before 2026-12-10, the customer's own ToroForge
        wallet). Not its amounts: ToroForge's changed shape between records (toroforge_records), so
        the money is proven on Toronet instead (money_arrived)."""
        expected_currency = payment.currency.strip().upper()
        expected_address = self.paid_to(payment)
        expected_txid = (payment.external_payment_id or "").strip()
        if not expected_txid or expected_txid != txid.strip() or not expected_address:
            return None
        for record in records:
            if not isinstance(record, dict):
                continue
            if str(record.get("TX_ID") or "").strip() != expected_txid:
                continue
            if str(record.get("TX_Currency") or "").strip().upper() != expected_currency:
                continue
            if str(record.get("TX_Address") or "").strip().lower() != expected_address:
                continue
            return record
        return None

    @staticmethod
    def paid_to(payment: PaymentTransaction) -> str:
        """The address a top-up was paid into (lower case), as saved when it started; "" if none."""
        details = payment.details or {}
        return str(details.get("paid_to") or details.get("wallet_address") or "").strip().lower()

    def toronet_line(self, rows: Any, *, payment: PaymentTransaction, record: dict[str, Any]) -> dict[str, Any] | None:
        """Toronet's line proving this top-up's money: the chain transaction its record names, into
        the address it was paid to, of at least what ToroForge was asked to take."""
        return toroforge_records.arrival(rows, chain_hash=toroforge_records.chain_hash(record) or "",
                                         address=self.paid_to(payment), currency=payment.currency.strip().upper(),
                                         at_least_minor=asked_minor(payment))

    async def money_arrived(self, payment: PaymentTransaction, record: dict[str, Any]) -> dict[str, Any] | None:
        """Ask Toronet whether the money of a payment ToroForge calls paid is in the project wallet:
        its line, or None. Raises when Toronet does not answer (nothing is decided on that).

        The project wallet takes every clinic's top-ups, and Toronet answers with its newest lines
        only: a payment checked late may be past the first read (review, 2026-12-16: only the newest
        100 were read). A full read without it is read again deeper; one shorter than asked is the
        whole history, so the money is not there. Still full at the deepest read: raises, as
        not found there is not "not there"."""
        address, currency = self.paid_to(payment), payment.currency.strip().upper()
        asked, deeper = FIRST_HISTORY_READ, iter(DEEPER_HISTORY_READS)
        rows = await self.payment_client.get_address_history(address=address, currency=currency)
        while True:
            line = self.toronet_line(rows, payment=payment, record=record)
            if line is not None or len(rows) < asked:
                return line
            asked = next(deeper, None)
            if asked is None:
                raise ToroForgeValidationError(
                    "This payment is older than the part of Toronet's history FumiSync reads; a person must check it")
            rows = await self.payment_client.get_address_history(address=address, currency=currency, count=asked)


    async def record_verified_funding_success(
            self,
            *,
            payment_transaction_id: UUID,
            provider_response: dict[str, Any],
            by: Actor,
            succeeded_at: datetime | None = None
    ) -> dict[str, Any]:
        
        succeeded_at = succeeded_at or self.utcnow()
        try:
            payment = (
                await self.db.scalar(select(PaymentTransaction).filter(PaymentTransaction.id == payment_transaction_id).with_for_update().execution_options(populate_existing=True).limit(1))
            )

            if not payment:
                raise ToroForgeValidationError("Payment transaction not Found")
            
            if not payment.wallet_id:
                raise ToroForgeValidationError("Payment transaction has no wallet reference")
            
            wallet = (
                await self.db.scalar(select(Wallet).filter(Wallet.id == payment.wallet_id).with_for_update().execution_options(populate_existing=True).limit(1))
            ) 

            if not wallet:
                raise ToroForgeValidationError("Wallet not found for payment transaction")
            
            ledger = await self.get_ledger_for_payment(payment.id, lock = True)

            if not ledger:
                raise ToroForgeValidationError("Pending ledger entry not found for payment transaction")

            log_ctx = {
                "payment_transaction_id": str(payment.id),
                "wallet_id": str(wallet.id),
                "ledger_entry_id": str(ledger.id),
                "external_payment_id": payment.external_payment_id,
                "amount_minor": payment.amount_minor,
                "currency": payment.currency,
            }

            logger.info("ToroForge funding success reconciliation started", extra=log_ctx)

            if (
                payment.status == PaymentTransactionStatus.SUCCEEDED and ledger.status == LedgerStatus.POSTED
            ):
                logger.info(
                    "ToroForge funding success reconciliation already applied",
                    extra=log_ctx,
                )

                return {
                    "payment_transaction_id": str(payment.id),
                    "ledger_entry_id": str(ledger.id),
                    "wallet_id": str(wallet.id),
                    "new_cached_balance_minor": wallet.cached_balance_minor,
                }
            
            if (payment.status != PaymentTransactionStatus.PENDING or ledger.status != LedgerStatus.PENDING
                or ledger.wallet_id != wallet.id or ledger.direction != LedgerDirection.CREDIT
                or ledger.amount_minor != payment.amount_minor or ledger.currency != payment.currency):
                raise ReconciliationRequired("Funding ledger requires reconciliation")
            external_payment_id = payment.external_payment_id or toroforge_records.start_txid(provider_response)

            if not external_payment_id:
                raise ToroForgeValidationError("Verified success payload is missing txid")
            record = provider_response.get("matched_record")
            line = provider_response.get("toronet_line")
            if (not record or not toroforge_records.paid(record) or not self.find_matching_fiat_transaction(
                    records=[record], payment=payment, txid=external_payment_id)
                    or self.toronet_line([line], payment=payment, record=record) is None):
                raise ToroForgeValidationError("Deposit lacks a successful provider response with matching transaction details")
            
            payment.external_payment_id = external_payment_id
            new_balance_minor = wallet.cached_balance_minor + payment.amount_minor
            if new_balance_minor > MAX_MINOR:
                raise ToroForgeValidationError("Wallet balance exceeds supported limits")

            payment.status = PaymentTransactionStatus.SUCCEEDED
            payment.failure_reason = None
            payment.failed_at = None
            payment.succeeded_at = succeeded_at
            # ToroForge's processing fee, paid on its payment page: the receipt's total includes it.
            payment.provider_fee_minor = toroforge_records.processing_fee_minor(record, line)
            payment.details = {
                **(payment.details or {}),
                "stage": "provider_verified_success",
                "provider_response_encrypted": encrypt_json_secret(provider_response),
            }

            ledger.status = LedgerStatus.POSTED
            ledger.external_transaction_id = external_payment_id
            ledger.balance_after_minor = new_balance_minor
            ledger.posted_at = succeeded_at
            ledger.failure_reason = None
            ledger.details = {
                **(ledger.details or {}),
                "stage": "provider_verified_success",
                "provider_response_encrypted": encrypt_json_secret(provider_response),
            }

            wallet.cached_balance_minor = new_balance_minor
            label = await wallet_label(self.db, wallet)
            record_event(self.db, by=by, action="funding_succeeded", category="money",
                         summary=f"{money(payment.amount_minor, payment.currency)} added to {label}",
                         target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))
            # The payer's receipt and the team's notices, saved with the money (never stopping it).
            receipt_queued = await funding_receipts.tell(self.db, payment=payment, wallet=wallet)

            await self.commit_and_refresh(
                payment,
                wallet,
                ledger,
                action="posting verified funding credit",
                log_ctx=log_ctx,
            )
            if receipt_queued:
                await line_queue.ring_account_emails()

            logger.info(
                "ToroForge funding success reconciliation completed",
                extra={
                    **log_ctx,
                    "new_cached_balance_minor": wallet.cached_balance_minor,
                },
            )

            return {
                "payment_transaction_id": str(payment.id),
                "ledger_entry_id": str(ledger.id),
                "wallet_id": str(wallet.id),
                "new_cached_balance_minor": wallet.cached_balance_minor,
            }
    
        except Exception:
            await self.db.rollback()
            raise


    async def record_verified_funding_failure(
            self,
            *,
            payment_transaction_id: UUID,
            reason: str,
            by: Actor,
            provider_response: dict[str, Any] | None = None
    ) -> None:
        
        try:
            payment = (
                await self.db.scalar(select(PaymentTransaction).filter(PaymentTransaction.id ==payment_transaction_id).with_for_update().limit(1))
            )

            if not payment:
                 raise ToroForgeValidationError("Payment transaction not found")
            
            ledger = await self.get_ledger_for_payment(payment.id, lock= True)
        
            if not ledger:
                raise ToroForgeValidationError("Pending ledger entry not found for payment transaction")
            
            log_ctx = {
                "payment_transaction_id": str(payment.id),
                "wallet_id": str(payment.wallet_id) if payment.wallet_id else None,
                "ledger_entry_id": str(ledger.id),
                "external_payment_id": payment.external_payment_id,
            }

            if (
                payment.status == PaymentTransactionStatus.SUCCEEDED or ledger.status == LedgerStatus.POSTED
            ):
                raise ToroForgeValidationError(
                    "Funding has already been posted successfully. Handle reversal separately."
                )
            
            if (
                payment.status == PaymentTransactionStatus.FAILED and ledger.status == LedgerStatus.FAILED
            ):
                logger.info(
                    "ToroForge funding failure reconciliation already applied",
                    extra={**log_ctx, "reason": reason},
                )
                return
            
            logger.warning(
                "ToroForge funding marked as failed after verification",
                extra={**log_ctx, "reason": reason},
            )

            payment.status = PaymentTransactionStatus.FAILED
            payment.failure_reason = reason
            payment.failed_at = self.utcnow()
            payment.details = {
                **(payment.details or {}),
                "stage": "provider_verified_failed",
                "provider_response_encrypted": encrypt_json_secret(provider_response or {}),
                "failure_reason": reason,
            }

            ledger.status = LedgerStatus.FAILED
            ledger.failure_reason = reason
            ledger.details = {
                **(ledger.details or {}),
                "stage": "provider_verified_failed",
                "provider_response_encrypted": encrypt_json_secret(provider_response or {}),
                "failure_reason": reason,
            }
            wallet = await self.db.get(Wallet, payment.wallet_id) if payment.wallet_id else None
            if wallet is not None:
                label = await wallet_label(self.db, wallet)
                record_event(self.db, by=by, action="funding_failed", category="money", status="failed",
                             summary=f"Adding {money(payment.amount_minor, payment.currency)} to {label} failed: {reason}",
                             target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))


            await self.commit_and_refresh(
                payment,
                ledger,
                action="saving verified funding failure",
                log_ctx=log_ctx,
            )

        except Exception:
            await self.db.rollback()
            raise


    async def get_ledger_for_payment(
            self,
            payment_id: UUID,
            *,
            lock: bool = False
    ) -> WalletLedgerEntry | None:
        
        query = (
            select(WalletLedgerEntry).where(
                WalletLedgerEntry.reference_type == "payment_transaction",
                WalletLedgerEntry.reference_id == str(payment_id),
                WalletLedgerEntry.entry_type == LedgerEntryType.TOP_UP,
                WalletLedgerEntry.direction == LedgerDirection.CREDIT,
            )
        )

        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)

        return await self.db.scalar(query.limit(1))
    


    async def commit_and_refresh(
            self,
            *entities: Any,
            action: str,
            log_ctx: dict[str, Any],
            duplicate_error_message: str | None = None
    ) -> None:
        try:
            for entity in entities:
                if isinstance(entity, PaymentTransaction):
                    record_audit(self.db,clinic_id=entity.clinic_id,entity_type="payment",entity_id=entity.id,
                                 action=entity.status.value,details={"wallet_id":str(entity.wallet_id)})
            await self.db.commit()
            for entity in entities:
                await self.db.refresh(entity)
            scopes = {(entity.clinic_id, entity.dso_id) for entity in entities
                      if isinstance(entity, (Wallet, PaymentTransaction))}
            for clinic_id, dso_id in scopes:
                await invalidate_billing_scope(clinic_id=clinic_id, dso_id=dso_id)
        
        except IntegrityError as exc:
            await self.db.rollback()
            logger.exception(
                "ToroForge funding database integrity error",
                extra={**log_ctx, "action": action},
            )
            if duplicate_error_message:
                raise ToroForgeValidationError(duplicate_error_message) from exc
            raise ToroForgeError(f"Database integrity error while {action}") from exc
        
        except SQLAlchemyError as exc:
            await self.db.rollback()
            logger.exception(
                "ToroForge funding database commit failed",
                extra={**log_ctx, "action": action},
            )
            raise ToroForgeError(f"Database error while {action}") from exc
        
    

    def amounts(self, payment: PaymentTransaction) -> dict[str, int]:
        """The top-up and our fee on top. No total: ToroForge adds its own fee at checkout."""
        return {"amount_minor": payment.amount_minor, "fee_minor": payment.fee_minor or 0}


    def build_funding_idempotency_key(
            self,
            request_id : str
    ) -> str:
        return f"funding:{request_id}"
    


    def extract_provider_response(self, details: dict[str, Any]) -> dict[str, Any]:
        provider_response = decode_json_secret(details["provider_response_encrypted"]) if details.get("provider_response_encrypted") else details.get("provider_response")
        return provider_response if isinstance(provider_response, dict) else {}
    

    def utcnow(self) -> datetime:
        return datetime.now(timezone.utc)
    
    


    




 


            






 

            










            
                                                                   
