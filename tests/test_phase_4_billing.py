"""Billing safety regressions; all provider and database boundaries are fake."""
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from app.services.billing.money import coerce_amount_decimal, to_amount_minor, balance_amount_to_minor
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.services.audit_logs import FUMISYNC
from app.services.billing.funding_service import ToroForgeFundingService
from app.services.external_operations import ExternalOperations, ReconciliationRequired, DefinitiveRejection
from app.models.entities import ExternalOperation, Wallet, WalletType, WalletStatus
from app.security.encryption import decode_json_secret
from sqlalchemy import func, select
from local_database import close_local_session, fake_async_session, local_session
import toroforge_shapes as shapes

_guard = None
def setUpModule():
    global _guard
    _guard = guarded_local_services();_guard.__enter__()
def tearDownModule():
    _guard.__exit__(None,None,None)


# FumiSync's project wallet at ToroForge: every top-up is paid into it (owner, 2026-12-10).
PROJECT = "0xproject"


def chain_of(txid):
    return f"0xchain{txid.lower()}"


def paid_record(txid="TX1", asked="10.00", **changes):
    """ToroForge's record of a top-up paid into the project wallet, as the real paid one came
    (toroforge_shapes): it names the chain transaction that minted the money (toroforge_records.paid).
    asked: what ToroForge was asked to take, in dollars ($10.00 here, fees off)."""
    return shapes.paid_record(address=PROJECT, asked=asked, toroforge_fee="1.65", txid=txid, chain=chain_of(txid),
                              **changes)


def line_for(txid="TX1", asked="10.00", **changes):
    """Toronet's line for that top-up's money arriving in the project wallet."""
    return shapes.toronet_line(address=PROJECT, asked=asked, toroforge_fee="1.65", chain=chain_of(txid), **changes)


def unpaid_record(txid="TX1"):
    """As the real unpaid record came (test_toroforge_replies): nothing paid, no chain transaction."""
    return paid_record(txid, TX_ChainTXID=None, TX_StatusID=0, TX_Approved=0, TX_PaidAmount=0)


class MoneySafetyTests(unittest.TestCase):
    def test_nonfinite_and_oversized_amounts_are_validation_errors(self):
        for value in ("NaN", "sNaN", "Infinity", "-Infinity", "1e100", "0", "-1"):
            with self.subTest(value=value), self.assertRaises(ToroForgeValidationError):
                to_amount_minor(amount=coerce_amount_decimal(value), currency="USD")

    def test_fractional_cents_are_not_silently_rounded(self):
        with self.assertRaises(ToroForgeValidationError):
            to_amount_minor(amount=Decimal("1.005"), currency="USD")
        self.assertEqual(to_amount_minor(amount=Decimal("1.00"), currency="USD"), 100)

    def test_zero_balance_is_valid_but_nonfinite_balance_is_not(self):
        self.assertEqual(balance_amount_to_minor(amount="0", currency="USD"), 0)
        for amount in ("NaN", "Infinity", "-1"):
            with self.assertRaises(ToroForgeValidationError):
                balance_amount_to_minor(amount=amount, currency="USD")


class FundingSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = fake_async_session()
        self.provider = MagicMock()
        self.provider.initialize_payment = AsyncMock()
        self.service = ToroForgeFundingService(self.db, self.provider)
        self.payment = self.started_with({"paid_to": "0xabc"})

    def started_with(self, details):
        """A $100.00 top-up, no fee, that ToroForge started as TX1; details as saved at its start."""
        return SimpleNamespace(currency="USD", amount_minor=10000, fee_minor=0, external_payment_id="TX1", details=details)

    def matches(self, record, payment=None):
        return self.service.find_matching_fiat_transaction(records=[record], payment=payment or self.payment, txid="TX1")

    async def test_currency_mismatch_is_rejected_before_provider(self):
        self.db.scalar.return_value = SimpleNamespace(id=uuid4(), currency="USD", status=WalletStatus.ACTIVE)
        with self.assertRaises(ToroForgeValidationError):
            await self.service.initialize_wallet_funding(wallet_id=uuid4(), request_id="one", amount="100",
                currency="NGN", payment_type="card", success_url="https://example.com/ok", cancel_url="https://example.com/no",
                started_by=FUMISYNC)
        self.provider.initialize_payment.assert_not_awaited()

    async def test_incomplete_or_mismatched_record_never_matches(self):
        # Its amounts are not the record's to say: their shape changed between records, so Toronet
        # proves the money (toroforge_records.arrival).
        record = {"TX_ID":"TX1", "TX_Currency":"usd", "TX_Address":"0xabc"}
        for bad in (None, record | {"TX_ID":"TX2"}, record | {"TX_Address":"0xother"}, record | {"TX_Currency":"NGN"}):
            self.assertIsNone(self.matches(bad))
        real = shapes.paid_record(address="0xabc")  # the real paid record: TX_AmountToken 0
        self.assertEqual(self.matches(real), real)

    async def test_matching_deposit_needs_no_extra_status_field(self):
        record = {"TX_ID":"TX1", "TX_Currency":"usd", "TX_Address":"0xabc"}
        self.assertEqual(self.matches(record), record)
        for key in record:
            bad = record.copy(); bad.pop(key)
            self.assertIsNone(self.matches(bad))

    async def test_a_record_must_be_paid_into_the_address_the_top_up_was_started_with(self):
        # Since 2026-12-10 that is FumiSync's project wallet ("paid_to"); a top-up started before
        # was paid into the customer's own ToroForge wallet ("wallet_address").
        record = {"TX_ID":"TX1", "TX_Currency":"usd", "TX_Address":"0xProject"}
        for details, found in (({"paid_to": "0xproject"}, True), ({"wallet_address": "0xPROJECT"}, True),
                               ({"paid_to": "0xother", "wallet_address": "0xproject"}, False),
                               ({"paid_to": "0xother"}, False), ({}, False)):
            with self.subTest(details=details):
                self.assertEqual(self.matches(record, self.started_with(details)), record if found else None)
        # No address saved at the start: nothing matches, not even a record with no address either.
        self.assertIsNone(self.matches(record | {"TX_Address": ""}, self.started_with({})))


class ExternalOperationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.service = ExternalOperations(self.db)
        self.resource = uuid4()

    async def asyncTearDown(self):
        await close_local_session(self.db, self.engine)

    async def execute(self, call, key="operation", request=None):
        return await self.service.execute(key=key, resource_id=self.resource, action="test",
            request=request or {"amount":100}, call=call, secrets={"password":"private"})

    async def test_the_journal_refuses_to_commit_someone_elses_changes(self):
        # Its commits must save only its own rows: pending changes mean the caller forgot to commit.
        from app.models.entities import Dso
        self.db.add(Dso(id=uuid4(), name="Pending", user_id=uuid4()))
        call = AsyncMock(return_value={"ok":True})
        with self.assertRaisesRegex(RuntimeError, "Commit or roll back your changes"):
            await self.execute(call)
        call.assert_not_awaited()
        self.assertIsNone(await self.service.get("operation"))

    async def test_intent_committed_before_provider_and_result_reused(self):
        async def provider():
            self.assertEqual((await self.service.get("operation")).state, "in_flight")
            self.assertFalse(self.db.new)
            return {"result":True, "private_result":"sensitive"}
        call = AsyncMock(side_effect=provider)
        await self.execute(call)
        await self.execute(call)
        call.assert_awaited_once()
        row = await self.service.get("operation")
        self.assertNotIn("private", row.secrets_encrypted)
        self.assertNotIn("sensitive", row.result_encrypted)

    async def test_timeout_and_new_keys_do_not_replay(self):
        call = AsyncMock(side_effect=TimeoutError("uncertain"))
        with self.assertRaises(TimeoutError): await self.execute(call)
        self.assertEqual((await self.service.get("operation")).state, "uncertain")
        for key in ("operation", "another"):
            with self.assertRaises(ReconciliationRequired): await self.execute(call, key)
        call.assert_awaited_once()

    async def test_changed_request_cannot_reuse_key(self):
        call = AsyncMock(return_value={"ok":True})
        await self.execute(call)
        # The journal's own error (billing still answers 400: tests/test_operation_errors.py).
        from app.domain.operations import OperationRequestMismatch
        with self.assertRaises(OperationRequestMismatch): await self.execute(call, request={"amount":200})
        call.assert_awaited_once()

    async def test_a_call_that_never_left_is_sent_again_straight_away(self):
        from app.domain.operations import RequestNotSent

        class NotReached(ConnectionError, RequestNotSent):
            pass
        with self.assertRaises(NotReached):
            await self.execute(AsyncMock(side_effect=NotReached("no connection")))
        [row] = (await self.db.scalars(select(ExternalOperation))).all()
        self.assertEqual((row.state, row.failure_code), ("failed", "not_sent:NotReached"))
        self.assertTrue(row.operation_key.startswith("operation#retired-"))  # kept as evidence
        call = AsyncMock(return_value={"ok": True})
        self.assertEqual(await self.execute(call), {"ok": True})  # the same key goes out at once
        call.assert_awaited_once()

    async def test_a_refused_request_is_never_sent_again_but_a_changed_one_is(self):
        from app.domain.operations import AlreadyRefused
        refused = AsyncMock(side_effect=DefinitiveRejection("no"))
        with self.assertRaises(DefinitiveRejection):
            await self.execute(refused, request={"username": "taken"})
        with self.assertRaises(AlreadyRefused):
            await self.execute(refused, request={"username": "taken"})
        refused.assert_awaited_once()

        call = AsyncMock(return_value={"ok": True})
        await self.execute(call, request={"username": "another"})  # a new attempt, same key
        call.assert_awaited_once()
        rows = (await self.db.scalars(select(ExternalOperation))).all()
        self.assertEqual(sorted((row.state, "#retired-" in row.operation_key) for row in rows),
                         [("failed", True), ("succeeded", False)])  # the refusal stays on record

    async def test_a_crm_or_dental_system_saying_no_frees_the_same_request_to_go_again(self):
        # Codex review #5: it answered, so it did not act. Once the clinic sets the cause right
        # (a calendar, its key), the same request goes out at once, with no check first.
        from app.domain.errors import CredentialsRejected, NotFound, RequestRefused
        for refusal in (RequestRefused("calendar not found"), NotFound("no such calendar"),
                        CredentialsRejected("key refused")):
            with self.subTest(refusal=type(refusal).__name__):
                self.resource, key = uuid4(), f"refused-{type(refusal).__name__}"
                with self.assertRaises(type(refusal)):
                    await self.execute(AsyncMock(side_effect=refusal), key=key)
                call = AsyncMock(return_value={"ok": True})
                self.assertEqual(await self.execute(call, key=key), {"ok": True})
                call.assert_awaited_once()
                kept = (await self.db.scalars(select(ExternalOperation).where(
                    ExternalOperation.operation_key.startswith(f"{key}#retired-")))).one()
                self.assertEqual((kept.state, kept.failure_code), ("failed", f"refused:{type(refusal).__name__}"))

    async def test_a_lost_answer_is_still_unknown(self):
        with self.assertRaises(TimeoutError):
            await self.execute(AsyncMock(side_effect=TimeoutError("no answer")))
        self.assertEqual((await self.service.get("operation")).state, "uncertain")
        with self.assertRaises(ReconciliationRequired):
            await self.execute(AsyncMock(return_value={"ok": True}))

    async def test_explicit_rejection_allows_new_operation_but_not_old_key(self):
        with self.assertRaises(DefinitiveRejection):
            await self.execute(AsyncMock(side_effect=DefinitiveRejection("rejected")))
        self.assertEqual((await self.service.get("operation")).state, "failed")
        call = AsyncMock(return_value={"ok":True})
        await self.execute(call, key="another")
        call.assert_awaited_once()


class ToroForgeNeverSentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.infrastructure.circuit_breaker import CircuitBreaker
        from app.infrastructure.providers.toroforge.client import ToroForgeClient
        from app.infrastructure.providers.toroforge.config import ToroforgeConfig
        config = ToroforgeConfig(network="test", base_url="https://toroforge.test", connectw_url="", payment_url="",
                                 deployer_url="", admin="admin", adminpwd="pwd", timeout_seconds=1.0)
        self.breaker = CircuitBreaker(max_failures=5, name="test")
        self.client = ToroForgeClient(config, breaker=self.breaker)
        self.addAsyncCleanup(self.client.aclose)

    async def write(self):
        return await self.client.call_write(method="POST", path="/api/payment/toro/", op="paymentinitialize", params=[])

    async def test_only_failures_before_sending_are_marked_not_sent(self):
        import httpx
        from app.domain.operations import RequestNotSent
        from app.infrastructure.providers.toroforge.exceptions import (
            ToroForgeNotReachedError, ToroForgeTimeoutError, ToroForgeUnavailableError)
        for error, expected, not_sent in ((httpx.ConnectError("refused"), ToroForgeNotReachedError, True),
                                          (httpx.ConnectTimeout("slow to connect"), ToroForgeNotReachedError, True),
                                          (httpx.ReadTimeout("no answer"), ToroForgeTimeoutError, False),
                                          (httpx.RemoteProtocolError("dropped"), ToroForgeUnavailableError, False)):
            with self.subTest(error=type(error).__name__), \
                    patch.object(self.client.client, "request", AsyncMock(side_effect=error)):
                with self.assertRaises(expected) as raised:
                    await self.write()
                self.assertEqual(isinstance(raised.exception, RequestNotSent), not_sent)
                if not_sent:
                    self.assertIsInstance(raised.exception, ToroForgeUnavailableError)  # billing still sees unavailable

    async def test_a_call_the_breaker_blocks_is_not_sent(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError
        for _ in range(5):
            self.breaker.on_failure()
        with patch.object(self.client.client, "request", AsyncMock()) as request:
            with self.assertRaises(ToroForgeNotReachedError):
                await self.write()
        request.assert_not_awaited()

    async def test_a_top_up_is_minted_and_carries_no_commission_rate(self):
        # exchange 72: ToroForge mints the top-up into the address it is paid to, FumiSync's project
        # wallet. Our fee is part of the amount asked for (owner, 2026-12-10), so the commission rate is 0.
        from app.infrastructure.providers.toroforge.payment_client import ToroForgePaymentClient
        payments = ToroForgePaymentClient(SimpleNamespace(
            config=SimpleNamespace(payment_url="https://pay.example"),
            call_write=AsyncMock(return_value={"result": True, "data": [{"TX_ID": "TX1"}]})))
        await payments.initialize_payment(
            admin="a", adminpwd="p", currency="USD", token="USD", address=PROJECT, amount="10.03",
            success_url="https://ok", cancel_url="https://no", payment_type="card")
        sent = {p["name"]: p["value"] for p in payments.client.call_write.await_args.kwargs["params"]}
        self.assertEqual((sent["exchange"], sent["commissionrate"]), ("72", "0"))
        self.assertEqual((sent["address"], sent["amount"]), (PROJECT, "10.03"))


class FundingFeeTests(unittest.IsolatedAsyncioTestCase):
    """FumiSync's fee on a top-up (owner, 2026-12-09): 0.3% by card, $1 by bank transfer."""

    def setUp(self):
        from app.config import settings
        for name, value in (("funding_card_fee_rate", "0.003"), ("funding_bank_fee_usd", "1.00")):
            active = patch.object(settings, name, Decimal(value))
            active.start()
            self.addCleanup(active.stop)

    def fee(self, payment_type, amount_minor, currency="USD"):
        from app.services.billing.funding_fees import funding_fee
        return funding_fee(payment_type=payment_type, amount_minor=amount_minor, currency=currency)

    def test_card_is_its_rate_of_the_amount_rounded_to_the_cent(self):
        # Half a cent rounds up: 0.3% of $15.00 is 4.5 cents, charged as 5.
        for amount_minor, fee_minor in ((100000, 300), (10000, 30), (2555, 8), (1500, 5), (100, 0)):
            with self.subTest(amount_minor=amount_minor):
                self.assertEqual(self.fee("card", amount_minor).fee_minor, fee_minor)

    def test_bank_is_one_flat_dollar_whatever_the_amount(self):
        for amount_minor in (50000, 100000, 30000, 101):
            with self.subTest(amount_minor=amount_minor):
                self.assertEqual(self.fee("bank", amount_minor).fee_minor, 100)

    def test_a_bank_top_up_must_be_more_than_its_fee(self):
        for amount_minor in (100, 50):
            with self.subTest(amount_minor=amount_minor), \
                    self.assertRaisesRegex(ToroForgeValidationError, "more than its 1.00 USD fee"):
                self.fee("bank", amount_minor)

    def test_a_naira_bank_top_up_and_fees_switched_off_cost_nothing(self):
        from app.config import settings
        self.assertEqual(self.fee("bank", 100000, "NGN").fee_minor, 0)
        with patch.object(settings, "funding_card_fee_rate", Decimal(0)), \
                patch.object(settings, "funding_bank_fee_usd", Decimal(0)):
            for payment_type in ("card", "bank"):
                self.assertEqual(self.fee(payment_type, 100000).fee_minor, 0)

    def test_another_payment_type_or_no_amount_is_refused(self):
        with self.assertRaisesRegex(ToroForgeValidationError, "Unsupported payment type"):
            self.fee("wire", 100000)
        with self.assertRaises(ToroForgeValidationError):
            self.fee("card", 0)

    def test_the_quote_shows_the_amount_and_our_fee_but_no_total(self):
        # ToroForge adds its own fee on its payment page, so a total shown here would not match (owner).
        from app.services.billing.funding_fees import quote
        shown = quote(amount="1000", payment_type="card", currency="usd")
        self.assertEqual((shown.amount_minor, shown.fee_minor), (100000, 300))
        self.assertEqual((shown.amount_display, shown.fee_display), ("$1,000", "$3"))
        self.assertNotIn("total_minor", shown.model_dump())
        shown = quote(amount="500", payment_type="bank", currency="USD")
        self.assertEqual((shown.amount_display, shown.fee_display), ("$500", "$1"))

    async def test_the_quote_route_checks_access_and_answers_400_for_a_bad_amount(self):
        from fastapi import HTTPException
        from app.controllers.billing import toroforge_funding as controller
        wallet = SimpleNamespace(currency="USD")
        with patch.object(controller, "get_wallet_for_access_check", AsyncMock(return_value=wallet)), \
                patch.object(controller, "require_wallet_funding_access", AsyncMock()) as access:
            shown = await controller.funding_fee_quote(uuid4(), amount="1000", payment_type="card",
                                                       current_user=SimpleNamespace(id=uuid4()), db=None)
            self.assertEqual(shown.fee_minor, 300)
            access.assert_awaited_once()
            with self.assertRaises(HTTPException) as refused:
                await controller.funding_fee_quote(uuid4(), amount="1", payment_type="bank",
                                                   current_user=SimpleNamespace(id=uuid4()), db=None)
            self.assertEqual(refused.exception.status_code, 400)


class FundingPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.config import settings
        project = patch.object(settings, "toroforge_project_address", PROJECT)
        project.start()
        self.addCleanup(project.stop)
        self.db,self.engine=await local_session()
        self.wallet=Wallet(id=uuid4(),clinic_id=uuid4(),wallet_type=WalletType.CLINIC,status=WalletStatus.ACTIVE,
            name="Lagoon",currency="USD",cached_balance_minor=0)
        self.db.add(self.wallet);await self.db.commit()
        self.wallet_id=self.wallet.id
        # Toronet's history of the project wallet shows both top-ups' money (line_for).
        self.client=SimpleNamespace(initialize_payment=AsyncMock(return_value={"result":True,"data":[{"TX_ID":"TX1"}]}),
                                    get_address_history=AsyncMock(return_value=[line_for("TX1"),line_for("TX2")]))
        self.client.client=SimpleNamespace(config=SimpleNamespace(admin="test",adminpwd="test"))
        self.service=ToroForgeFundingService(self.db,self.client)
        self.cache=patch("app.services.billing.funding_service.invalidate_billing_scope");self.cache.start()
    async def asyncTearDown(self):self.cache.stop();await close_local_session(self.db,self.engine)
    async def initialize(self,key="one",amount="10",wallet_id=None,payment_type="card"):
        return await self.service.initialize_wallet_funding(wallet_id=wallet_id or self.wallet.id,request_id=key,amount=amount,
            currency="USD",payment_type=payment_type,success_url="https://example.com/ok",cancel_url="https://example.com/no",
            started_by=FUMISYNC)
    async def test_key_reuse_is_scoped_and_request_bound(self):
        first=await self.initialize()
        self.assertEqual(first["payment_transaction_id"],(await self.initialize())["payment_transaction_id"])
        with self.assertRaises(ToroForgeValidationError):await self.initialize(amount="20")
        second=Wallet(id=uuid4(),clinic_id=uuid4(),wallet_type=WalletType.CLINIC,status=WalletStatus.ACTIVE,
            name="Harbour",currency="USD")
        self.db.add(second);await self.db.commit()
        self.client.initialize_payment.return_value={"result":True,"data":[{"TX_ID":"TX2"}]}
        self.assertNotEqual(first["payment_transaction_id"],(await self.initialize(wallet_id=second.id))["payment_transaction_id"])
        self.assertEqual(self.client.initialize_payment.await_count,2)
    async def test_a_funding_start_that_never_left_is_failed_and_another_can_start(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError
        from app.models.entities import PaymentTransaction, PaymentTransactionStatus
        self.client.initialize_payment.side_effect = ToroForgeNotReachedError("circuit breaker is open")
        with self.assertRaises(ToroForgeNotReachedError):await self.initialize()
        payment=(await self.db.scalars(select(PaymentTransaction).execution_options(populate_existing=True))).one()
        self.assertEqual((payment.status,payment.failure_reason),
                         (PaymentTransactionStatus.FAILED,"ToroForge could not be reached; nothing was started"))
        self.client.initialize_payment.side_effect = None
        await self.initialize(key="two")  # not blocked as pending
        self.assertEqual(self.client.initialize_payment.await_count,2)
    async def test_a_start_toroforge_did_not_answer_is_failed_and_another_can_start(self):
        # Nobody got a link, so nobody can pay it (owner, 2026-12-10): failed at once.
        self.client.initialize_payment.side_effect=TimeoutError("unknown")
        with self.assertRaises(TimeoutError):await self.initialize()
        self.assertEqual((await self.initialize())["status"],"failed")  # the same request: its outcome, not sent again
        self.client.initialize_payment.assert_awaited_once()
        self.client.initialize_payment.side_effect=None
        await self.initialize(key="another")  # not blocked
        self.assertEqual(self.client.initialize_payment.await_count,2)
    async def test_successful_lookup_credits_once_without_settlement_configuration(self):
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment=(await self.db.scalars(select(PaymentTransaction))).one()
        self.client.get_payment_by_txid=AsyncMock(return_value={"result":False,"data":[paid_record()]})
        for _ in range(2):
            result=await self.service.verify_wallet_deposit(wallet_id=self.wallet.id,
                payment_transaction_id=payment.id,txid="TX1",checked_by=FUMISYNC)
            self.assertEqual(result["status"],"succeeded")
        self.assertEqual(self.wallet.cached_balance_minor,1000)
        self.assertNotIn("provider_response",payment.details)
        saved=decode_json_secret(payment.details["provider_response_encrypted"])
        self.assertEqual((saved["matched_record"]["TX_ID"],saved["toronet_line"]["EV_Hash"]),("TX1",chain_of("TX1")))

    async def test_an_unpaid_record_never_credits(self):
        # ToroForge's "result" says nothing (false even when found): the record's own fields do.
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment=(await self.db.scalars(select(PaymentTransaction))).one()
        # Capture ids once: each rejection rolls back, which expires the loaded rows.
        payment_id,wallet_id=payment.id,self.wallet.id
        record=unpaid_record()
        for flag in (False,True,None):
            self.client.get_payment_by_txid=AsyncMock(return_value={"result":flag,"data":[record]})
            with self.assertRaisesRegex(ToroForgeValidationError,"not been paid yet"):
                await self.service.verify_wallet_deposit(wallet_id=wallet_id,payment_transaction_id=payment_id,txid="TX1",
                                                         checked_by=FUMISYNC)
            with self.assertRaises(ToroForgeValidationError):
                await self.service.record_verified_funding_success(by=FUMISYNC,payment_transaction_id=payment_id,
                    provider_response={"result":flag,"matched_record":record})
            await self.db.refresh(self.wallet)
            self.assertEqual(self.wallet.cached_balance_minor,0)

    async def test_a_paid_record_is_credited_only_with_toronets_line_for_its_money(self):
        # The record naming its chain transaction is ToroForge's word; Toronet's line is the proof.
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment_id=(await self.db.scalars(select(PaymentTransaction))).one().id
        self.lookup_finds(paid_record())
        for history in ([],[line_for("TX2")],[line_for(EV_Value=9.99)],[line_for(EV_To="0xelsewhere")]):
            with self.subTest(history=history):
                self.client.get_address_history=AsyncMock(return_value=history)
                with self.assertRaisesRegex(ToroForgeValidationError,"hasn't reached FumiSync's wallet yet"):
                    await self.verify(payment_id,"TX1")
                await self.db.refresh(self.wallet)
                self.assertEqual(self.wallet.cached_balance_minor,0)
        # Nor can the posting step be handed the record without its line, or with another's.
        for line in (None,line_for("TX2"),line_for(EV_Value=9.99)):
            with self.subTest(line=line),self.assertRaises(ToroForgeValidationError):
                await self.service.record_verified_funding_success(by=FUMISYNC,payment_transaction_id=payment_id,
                    provider_response={"result":True,"matched_record":paid_record(),"toronet_line":line})
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,0)
        self.client.get_address_history=AsyncMock(return_value=[line_for()])
        self.assertEqual((await self.verify(payment_id,"TX1"))["status"],"succeeded")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,1000)


    def fees(self, card="0.003", bank="1.00"):
        """The owner's fees (2026-12-09): 0.3% by card, $1 by bank transfer."""
        from app.config import settings
        for name, value in (("funding_card_fee_rate", card), ("funding_bank_fee_usd", bank)):
            active = patch.object(settings, name, Decimal(value))
            active.start()
            self.addCleanup(active.stop)

    def sent(self):
        """What ToroForge was last asked to start."""
        return self.client.initialize_payment.await_args.kwargs

    async def test_no_fee_is_asked_for_or_kept_while_fees_are_off(self):
        result = await self.initialize()
        self.assertEqual((self.sent()["address"], self.sent()["amount"]), (PROJECT, "10.00"))
        self.assertNotIn("commission_rate", self.sent())
        self.assertEqual((result["amount_minor"], result["fee_minor"]), (1000, 0))
        self.assertNotIn("total_minor", result)

    async def test_a_card_top_up_asks_for_the_amount_and_our_fee_as_one_payment_into_the_project_wallet(self):
        # Not the wallet's own address, and no commission rate: the client's "0" goes out and
        # the fee stays in the project wallet with the rest (owner, 2026-12-10).
        from app.models.entities import Audit_logs, PaymentTransaction
        self.fees()
        result = await self.initialize(amount="1000")
        self.assertEqual((self.sent()["address"], self.sent()["amount"]), (PROJECT, "1003.00"))
        self.assertNotIn("commission_rate", self.sent())
        self.assertEqual((result["amount_minor"], result["fee_minor"]), (100000, 300))
        self.assertNotIn("total_minor", result)  # ToroForge adds its own fee at checkout: no total
        payment = (await self.db.scalars(select(PaymentTransaction))).one()
        self.assertEqual((payment.amount_minor, payment.fee_minor, payment.details["paid_to"],
                          payment.details["provider_amount"]), (100000, 300, PROJECT, "1003.00"))
        self.assertNotIn("commission_rate", payment.details)
        self.assertNotIn("wallet_address", payment.details)
        self.assertEqual((await self.initialize(amount="1000"))["fee_minor"], 300)  # the same request: the same fee
        self.client.initialize_payment.assert_awaited_once()
        started = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_started"))).one()
        self.assertIn("1,000.00 USD", started.summary)
        self.assertTrue(started.summary.endswith(", plus a 3.00 USD fee"), started.summary)

    async def test_a_bank_top_up_asks_for_the_amount_and_one_dollar_as_one_payment(self):
        self.fees()
        result = await self.initialize(amount="500", payment_type="bank")
        self.assertEqual((self.sent()["address"], self.sent()["amount"]), (PROJECT, "501.00"))
        self.assertNotIn("commission_rate", self.sent())
        self.assertEqual((result["amount_minor"], result["fee_minor"]), (50000, 100))

    async def test_the_money_must_cover_the_top_up_and_our_fee_and_only_the_top_up_is_credited(self):
        from app.models.entities import PaymentTransaction
        self.fees()
        await self.initialize(amount="10")  # fee 0.03: ToroForge is asked for $10.03
        payment_id = (await self.db.scalars(select(PaymentTransaction))).one().id
        self.lookup_finds(paid_record(asked="10.03"))
        self.client.get_address_history = AsyncMock(return_value=[line_for(asked="10.03", EV_Value=10.02)])
        with self.assertRaisesRegex(ToroForgeValidationError, "hasn't reached"):
            await self.verify(payment_id, "TX1")
        self.client.get_address_history = AsyncMock(return_value=[line_for(asked="10.03")])
        self.assertEqual((await self.verify(payment_id, "TX1"))["status"], "succeeded")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor, 1000)  # the fee is ours, never the wallet's

    def lookup_finds(self,*records):
        # getfiattransactions_txid: ToroForge returns the record for whichever txid is asked.
        # As it really answers (test_toroforge_replies): result false, the record in it.
        found={record["TX_ID"]:record for record in records}
        async def lookup(*,admin,adminpwd,txid):
            return {"result":False,"data":[found[txid]]}
        self.client.get_payment_by_txid=AsyncMock(side_effect=lookup)
    async def verify(self,payment_id,txid):
        # The wallet id comes from the URL in the API; a refused attempt's rollback expires self.wallet.
        return await self.service.verify_wallet_deposit(wallet_id=self.wallet_id,payment_transaction_id=payment_id,txid=txid,
                                                        checked_by=FUMISYNC)
    async def test_a_deposit_waits_for_its_chain_transaction_then_is_credited(self):
        # Every top-up lands in the one project wallet, so its balance cannot say whose payment
        # arrived: ToroForge's record must show the chain transaction that minted this one.
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment_id=(await self.db.scalars(select(PaymentTransaction))).one().id
        self.lookup_finds(paid_record(TX_ChainTXID=""))  # the gateway says paid, nothing on chain yet
        with self.assertRaisesRegex(ToroForgeValidationError,"not been paid yet"):
            await self.verify(payment_id,"TX1")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,0)
        self.lookup_finds(paid_record())  # now it is on chain
        self.assertEqual((await self.verify(payment_id,"TX1"))["status"],"succeeded")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,1000)
    async def test_one_payment_record_credits_only_its_own_top_up(self):
        # Both top-ups are paid into the same project wallet: only a top-up's own TX_ID credits it.
        from app.models.entities import PaymentTransaction
        await self.initialize(key="one")
        self.client.initialize_payment.return_value={"result":True,"data":[{"TX_ID":"TX2"}]}
        await self.initialize(key="two")
        payments={p.external_payment_id:p.id for p in (await self.db.scalars(select(PaymentTransaction))).all()}
        self.lookup_finds(paid_record("TX1"),unpaid_record("TX2"))
        self.assertEqual((await self.verify(payments["TX1"],"TX1"))["status"],"succeeded")
        # The first one's paid record cannot credit the second, however it is offered.
        with self.assertRaisesRegex(ToroForgeValidationError,"does not match"):
            await self.verify(payments["TX2"],"TX1")
        with self.assertRaises(ToroForgeValidationError):
            await self.service.record_verified_funding_success(by=FUMISYNC,payment_transaction_id=payments["TX2"],
                provider_response={"result":True,"matched_record":paid_record("TX1"),"toronet_line":line_for("TX1")})
        with self.assertRaisesRegex(ToroForgeValidationError,"not been paid yet"):
            await self.verify(payments["TX2"],"TX2")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,1000)
        self.lookup_finds(paid_record("TX1"),paid_record("TX2"))  # the second one is paid
        self.assertEqual((await self.verify(payments["TX2"],"TX2"))["status"],"succeeded")
        self.assertEqual((await self.verify(payments["TX1"],"TX1"))["status"],"succeeded")  # checked again: no second credit
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,2000)


class DatabaseInvariantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):self.db,self.engine=await local_session()
    async def asyncTearDown(self):await close_local_session(self.db,self.engine)
    async def test_multiple_clinic_wallets_allowed_but_second_treasury_rejected(self):
        from sqlalchemy.exc import IntegrityError
        dso=uuid4()
        self.db.add_all([Wallet(id=uuid4(),dso_id=dso,clinic_id=uuid4(),wallet_type=WalletType.CLINIC,name="Harbour"),
                         Wallet(id=uuid4(),dso_id=dso,clinic_id=uuid4(),wallet_type=WalletType.CLINIC,name="Lagoon"),
                         Wallet(id=uuid4(),dso_id=dso,wallet_type=WalletType.DSO_TREASURY,name="Bright Smiles")])
        await self.db.commit()
        self.db.add(Wallet(id=uuid4(),dso_id=dso,wallet_type=WalletType.DSO_TREASURY,name="Bright Smiles 2"))
        with self.assertRaises(IntegrityError):await self.db.commit()
        await self.db.rollback()
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(Wallet)),3)
    async def test_wallets_may_share_a_name_but_never_an_address(self):
        # Owner, 2026-12-10: the address is unique (uq_wallet_address), the name need not be.
        from sqlalchemy.exc import IntegrityError
        from app.domain.wallet_address import new_address
        address=new_address()
        self.db.add_all([Wallet(id=uuid4(),clinic_id=uuid4(),wallet_type=WalletType.CLINIC,name="Harbour Dental",address=address),
                         Wallet(id=uuid4(),clinic_id=uuid4(),wallet_type=WalletType.CLINIC,name="HARBOUR dental")])
        await self.db.commit()
        self.db.add(Wallet(id=uuid4(),clinic_id=uuid4(),wallet_type=WalletType.CLINIC,name="Other",address=address))
        with self.assertRaises(IntegrityError):await self.db.commit()
        await self.db.rollback()
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(Wallet)),2)
    async def test_duplicate_active_membership_is_rejected_but_inactive_history_allowed(self):
        from sqlalchemy.exc import IntegrityError
        from app.models.entities import RoleAssignment,RoleType,ScopeType
        user,dso=uuid4(),uuid4()
        self.db.add_all([RoleAssignment(user_id=user,dso_id=dso,scope_type=ScopeType.DSO,role=RoleType.ADMIN,is_active=True),
                         RoleAssignment(user_id=user,dso_id=dso,scope_type=ScopeType.DSO,role=RoleType.ADMIN,is_active=False)])
        await self.db.commit()
        self.db.add(RoleAssignment(user_id=user,dso_id=dso,scope_type=ScopeType.DSO,role=RoleType.ADMIN,is_active=True))
        with self.assertRaises(IntegrityError):await self.db.commit()
        await self.db.rollback()
    async def test_deleting_appointment_cannot_cascade_up_to_patient_or_clinic(self):
        from app.models.entities import Appointments
        from sqlalchemy import inspect
        mapper=inspect(Appointments)
        for name in ("clinic","patient"):
            self.assertNotIn("delete",mapper.relationships[name].cascade)
