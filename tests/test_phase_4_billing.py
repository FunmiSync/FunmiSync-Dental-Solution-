"""Billing safety regressions; all provider and database boundaries are fake."""
import unittest
from datetime import datetime, timedelta, timezone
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
from app.models.entities import ExternalOperation, Wallet, WalletType, WalletStatus, RegisteredClinics, WalletTransfer, WalletTransferStatus
from app.models.entities import ScopeType, WalletCreationRequest
from app.security.encryption import encrypt_secret, decode_json_secret
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from local_database import close_local_session, fake_async_session, local_session

_guard = None
def setUpModule():
    global _guard
    _guard = guarded_local_services();_guard.__enter__()
def tearDownModule():
    _guard.__exit__(None,None,None)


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
        self.payment = SimpleNamespace(currency="USD", amount_minor=10000, external_payment_id="TX1")
        self.wallet = SimpleNamespace(id=uuid4(), external_wallet_address="0xabc", currency="USD")

    async def test_currency_mismatch_is_rejected_before_provider(self):
        self.db.scalar.return_value = SimpleNamespace(
            id=self.wallet.id, currency="USD", status=__import__('app.models.entities',fromlist=['WalletStatus']).WalletStatus.ACTIVE,
            external_wallet_address="0xabc", kyc_verified=True)
        with self.assertRaises(ToroForgeValidationError):
            await self.service.initialize_wallet_funding(wallet_id=self.wallet.id, request_id="one", amount="100",
                currency="NGN", payment_type="card", success_url="https://example.com/ok", cancel_url="https://example.com/no",
                started_by=FUMISYNC)
        self.provider.initialize_payment.assert_not_awaited()

    async def test_incomplete_or_mismatched_record_never_matches(self):
        record = {"TX_ID":"TX1", "TX_Currency":"USD", "TX_Address":"0xabc", "TX_Amount":"100"}
        for bad in (None, record | {"TX_Amount":None}, record | {"TX_ID":"TX2"},
                    record | {"TX_Address":"0xother"}, record | {"TX_Currency":"NGN"}, record | {"TX_Amount":"101"}):
            self.assertIsNone(self.service.find_matching_fiat_transaction(records=[bad],payment=self.payment,
                              wallet=self.wallet,txid="TX1"))

    async def test_matching_deposit_needs_no_extra_status_field(self):
        record = {"TX_ID":"TX1", "TX_Currency":"USD", "TX_Address":"0xabc", "TX_Amount":"100"}
        self.assertEqual(self.service.find_matching_fiat_transaction(records=[record],payment=self.payment,
                         wallet=self.wallet,txid="TX1"),record)
        for key in record:
            bad = record.copy(); bad.pop(key)
            self.assertIsNone(self.service.find_matching_fiat_transaction(records=[bad],payment=self.payment,
                              wallet=self.wallet,txid="TX1"))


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
        return await self.client.call_write(method="POST", path="/keystore", op="createkey", params=[])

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

    async def test_a_name_toroforge_refuses_is_a_definite_no(self):
        from app.infrastructure.providers.toroforge.tns_client import ToroForgeTNSClient
        tns = ToroForgeTNSClient(SimpleNamespace(call_write=AsyncMock(return_value={"result": False})))
        with self.assertRaisesRegex(DefinitiveRejection, "refused to register the name clinic1"):
            await tns.set_name(address="0xabc", password="pwd", username="clinic1")
        tns.client.call_write.return_value = {}  # no clear answer: not a refusal
        with self.assertRaises(ToroForgeValidationError) as raised:
            await tns.set_name(address="0xabc", password="pwd", username="clinic1")
        self.assertNotIsInstance(raised.exception, DefinitiveRejection)


class DurableTransferTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.dso_id, self.clinic_id = uuid4(), uuid4()
        self.db.add(RegisteredClinics(id=self.clinic_id, crm_type="ghl", clinic_name="Test",clinic_number=1,
            clinic_timezone="UTC", od_developer_key="unused", od_customer_key="unused", crm_api_key="unused",
            location_id="location",calendar_id="calendar",owner_id=uuid4(),dso_id=self.dso_id))
        self.sender = Wallet(id=uuid4(),dso_id=self.dso_id,wallet_type=WalletType.DSO_TREASURY,status=WalletStatus.ACTIVE,
            currency="USD",cached_balance_minor=10000,external_wallet_address="0xsender",external_wallet_password_encrypted=encrypt_secret("password"))
        self.receiver = Wallet(id=uuid4(),clinic_id=self.clinic_id,dso_id=self.dso_id,wallet_type=WalletType.CLINIC,
            status=WalletStatus.ACTIVE,currency="USD",cached_balance_minor=0,external_wallet_address="0xreceiver")
        self.db.add_all([self.sender,self.receiver]); await self.db.commit()
        self.client = SimpleNamespace(make_inter_wallet_transfer=AsyncMock(return_value={"result":True,"data":[{"TX_ID":"TRANSFER1"}]}))
        from app.services.billing.wallet_transfer_service import ToroForgeWalletTransferService
        self.service = ToroForgeWalletTransferService(self.db,self.client)
        self.cache = patch("app.services.billing.wallet_transfer_service.invalidate_billing_scope");self.cache.start()

    async def asyncTearDown(self):
        self.cache.stop();await close_local_session(self.db,self.engine)

    async def send(self,key="one",amount="25"):
        return await self.service.transfer_from_dso_to_clinic(dso_id=self.dso_id,clinic_id=self.clinic_id,amount=amount,
            currency="USD",idempotency_key=key,initiated_by_user_id=uuid4())

    async def test_a_transfer_that_never_left_is_failed_and_the_next_one_goes(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError
        self.client.make_inter_wallet_transfer.side_effect = ToroForgeNotReachedError("circuit breaker is open")
        with self.assertRaises(ToroForgeNotReachedError):
            await self.send()
        transfer = (await self.db.scalars(select(WalletTransfer).execution_options(populate_existing=True))).one()
        self.assertEqual((transfer.status, transfer.failure_reason),
                         (WalletTransferStatus.FAILED, "ToroForge could not be reached; nothing was sent"))
        self.client.make_inter_wallet_transfer.side_effect = None
        self.assertEqual((await self.send(key="two"))["status"], "completed")  # not blocked as pending

    async def test_confirmed_transfer_posts_once_and_mismatch_is_rejected(self):
        result = await self.send()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.sender.cached_balance_minor,7500)
        self.assertEqual(self.receiver.cached_balance_minor,2500)
        self.assertTrue((await self.send())["reused"])
        with self.assertRaises(ToroForgeValidationError): await self.send(amount="30")
        self.client.make_inter_wallet_transfer.assert_awaited_once()

    async def test_uncertain_transfer_retains_intent_and_blocks_new_key(self):
        self.client.make_inter_wallet_transfer.side_effect = TimeoutError("unknown")
        with self.assertRaises(TimeoutError): await self.send()
        transfer = (await self.db.scalars(select(WalletTransfer))).one()
        self.assertEqual(transfer.status,WalletTransferStatus.PENDING)
        self.assertEqual((await self.send())["status"], "pending")
        with self.assertRaises(ReconciliationRequired): await self.send(key="different")
        self.client.make_inter_wallet_transfer.assert_awaited_once()

    async def test_local_failure_after_remote_success_can_resume_without_sending(self):
        original = self.service.post_confirmed_transfer
        with patch.object(self.service,"post_confirmed_transfer",side_effect=RuntimeError("local failure")):
            with self.assertRaises(RuntimeError): await self.send()
        result = await self.send()
        self.assertEqual(result["status"], "completed")
        self.client.make_inter_wallet_transfer.assert_awaited_once()

    async def test_result_true_with_transaction_id_posts_without_extra_status_fields(self):
        # ToroForge's contract: result=true plus a TX_ID means the money moved.
        result = await self.send()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["external_transaction_id"], "TRANSFER1")
        await self.db.refresh(self.sender); await self.db.refresh(self.receiver)
        self.assertEqual((self.sender.cached_balance_minor, self.receiver.cached_balance_minor), (7500, 2500))

    async def test_acknowledgement_without_transaction_id_does_not_post_balances(self):
        self.client.make_inter_wallet_transfer.return_value = {"result":True,"data":[]}
        with self.assertRaises(ReconciliationRequired): await self.send()
        await self.db.refresh(self.sender); await self.db.refresh(self.receiver)
        self.assertEqual(self.sender.cached_balance_minor,10000)
        self.assertEqual(self.receiver.cached_balance_minor,0)
        # The outcome is unknown: the same key reports pending, any other key is blocked.
        self.assertEqual((await self.send())["status"], "pending")
        with self.assertRaises(ReconciliationRequired): await self.send(key="different")
        self.client.make_inter_wallet_transfer.assert_awaited_once()


class WalletTestCase(unittest.IsolatedAsyncioTestCase):
    """One clinic wallet to create, with fake ToroForge key and name services."""
    async def asyncSetUp(self):
        self.db,self.engine=await local_session()
        self.keys=SimpleNamespace(create_keystore=AsyncMock(return_value="0xnew"),verify_key=AsyncMock(return_value=True),
                                  update_key_password=AsyncMock(return_value={"result":True}))
        self.tns=SimpleNamespace(assert_name_available=AsyncMock(),set_name=AsyncMock(),
                                 get_address_for_name=AsyncMock(return_value="0xnew"))
        from app.services.billing.wallet_service import ToroForgeWalletService
        self.service=ToroForgeWalletService(self.db,self.keys,self.tns)
        self.cache=patch("app.services.billing.wallet_service.invalidate_billing_scope");self.cache.start()
        self.clinic_id=uuid4()
    async def asyncTearDown(self):self.cache.stop();await close_local_session(self.db,self.engine)
    async def provision(self, username="testname"):
        return await self.service.create_and_provision_wallet(username=username,wallet_type=WalletType.CLINIC,
                                                              clinic_id=self.clinic_id,dso_id=None)
    async def wallet(self):
        return (await self.db.scalars(select(Wallet).execution_options(populate_existing=True))).one()
    async def naming(self):
        rows = (await self.db.scalars(select(ExternalOperation).where(ExternalOperation.action == "wallet_tns"))).all()
        return sorted((row.state, "#retired-" in row.operation_key) for row in rows)


class WalletRecoveryTests(WalletTestCase):
    async def test_a_taken_username_can_be_replaced_by_another(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeDuplicateNameError
        self.tns.assert_name_available.side_effect = ToroForgeDuplicateNameError("Toroforge username is already taken")
        with self.assertRaises(ToroForgeDuplicateNameError):
            await self.provision("taken")
        self.tns.assert_name_available.side_effect = None
        result = await self.provision("another")
        wallet = await self.wallet()
        self.assertEqual((wallet.id, wallet.external_wallet_username, wallet.status),
                         (result.wallet_id, "another", WalletStatus.ACTIVE))
        self.assertEqual(self.tns.set_name.await_args.kwargs["username"], "another")
        self.keys.create_keystore.assert_awaited_once()
    async def test_a_name_toroforge_refuses_is_never_sent_again_but_another_name_is(self):
        from app.domain.operations import AlreadyRefused
        from app.infrastructure.providers.toroforge.exceptions import DefinitiveRejection as Refused
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeDuplicateNameError
        self.tns.set_name.side_effect = Refused("ToroForge refused to register the name taken")
        with self.assertRaises(Refused):
            await self.provision("taken")
        # The same name again: the check answers "taken" before anything is written ...
        self.tns.assert_name_available.side_effect = ToroForgeDuplicateNameError("Toroforge username is already taken")
        with self.assertRaises(ToroForgeDuplicateNameError):
            await self.provision("taken")
        # ... and if the check passes, the journal still never resends the refused name.
        self.tns.assert_name_available.side_effect = None
        with self.assertRaises(AlreadyRefused):
            await self.provision("taken")
        self.assertEqual(self.tns.set_name.await_count, 1)

        self.tns.set_name.side_effect = None
        await self.provision("another")
        self.assertEqual(((await self.wallet()).status, self.tns.set_name.await_count), (WalletStatus.ACTIVE, 2))
        self.keys.create_keystore.assert_awaited_once()  # the key made first is kept
        self.assertEqual(await self.naming(), [("applied", False), ("failed", True)])
    async def test_a_new_username_waits_while_the_old_name_may_be_registered(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeWalletCreationError
        self.tns.set_name.side_effect = TimeoutError("unknown")
        with self.assertRaises(TimeoutError):
            await self.provision("first")
        with self.assertRaisesRegex(ToroForgeWalletCreationError, "partial external state"):
            await self.provision("second")
    async def test_a_keystore_call_that_never_left_is_made_on_the_next_try(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError
        self.keys.create_keystore.side_effect = [ToroForgeNotReachedError("circuit breaker is open"), "0xnew"]
        with self.assertRaises(ToroForgeNotReachedError):
            await self.provision()
        await self.provision()
        self.assertEqual(((await self.wallet()).status, self.keys.create_keystore.await_count), (WalletStatus.ACTIVE, 2))
    async def test_naming_timeout_recovers_by_read_without_creating_another_wallet(self):
        self.tns.set_name.side_effect=TimeoutError("unknown")
        with self.assertRaises(TimeoutError):await self.provision()
        wallet=(await self.db.scalars(select(Wallet))).one()
        self.assertEqual(wallet.external_wallet_address,"0xnew")
        self.assertTrue(wallet.external_wallet_password_encrypted)
        result=await self.provision()
        self.assertEqual(result.wallet_id,wallet.id)
        self.assertEqual(wallet.status,WalletStatus.ACTIVE)
        self.keys.create_keystore.assert_awaited_once()
        self.tns.set_name.assert_awaited_once()
        self.tns.get_address_for_name.assert_awaited_once()
    async def test_keystore_timeout_never_mints_a_second_key(self):
        self.keys.create_keystore.side_effect=TimeoutError("unknown")
        with self.assertRaises(TimeoutError):await self.provision()
        with self.assertRaises(ReconciliationRequired):await self.provision()
        self.keys.create_keystore.assert_awaited_once()
    async def test_rotation_recovers_only_after_new_password_is_verified(self):
        from app.security.encryption import decode_secret
        wallet=Wallet(id=uuid4(),clinic_id=self.clinic_id,wallet_type=WalletType.CLINIC,
                      external_wallet_address="0xnew",external_wallet_password_encrypted=encrypt_secret("old"))
        self.db.add(wallet);await self.db.commit()
        self.keys.update_key_password.side_effect=TimeoutError("unknown")
        with self.assertRaises(TimeoutError):await self.service.update_wallet_password(wallet_id=wallet.id,source="tools",why={"by":"test"})
        op=(await self.db.scalars(select(ExternalOperation))).one()
        candidate=decode_json_secret(op.secrets_encrypted)["new_password"]
        await self.db.refresh(wallet)
        self.assertEqual(decode_secret(wallet.external_wallet_password_encrypted),"old")
        self.keys.verify_key.return_value=False
        with self.assertRaises(ReconciliationRequired):await self.service.update_wallet_password(wallet_id=wallet.id,source="tools",why={"by":"test"})
        self.keys.verify_key.return_value=True
        await self.service.update_wallet_password(wallet_id=wallet.id,source="tools",why={"by":"test"})
        self.assertEqual(decode_secret(wallet.external_wallet_password_encrypted),candidate)
        self.assertEqual(op.state,"applied")
        self.keys.update_key_password.assert_awaited_once()


class WalletRequestTests(WalletTestCase):
    """A wallet creation request (one Idempotency-Key) ends succeeded or failed. A worker that
    stops part way must not leave it "in progress" for good, refusing every retry."""

    async def create(self, key="click-1", username="testname"):
        return await self.service.create_and_provision_wallet_with_idempotency(
            idempotency_key=key, scope_type=ScopeType.CLINIC, wallet_type=WalletType.CLINIC,
            clinic_id=self.clinic_id, dso_id=None, username=username)

    async def statuses(self):
        rows = (await self.db.scalars(select(WalletCreationRequest).execution_options(populate_existing=True))).all()
        return sorted(row.status.value for row in rows)

    async def stopped_while_verifying(self, key="click-1"):
        """The worker stops once the key is made and the name registered, before the check."""
        self.keys.verify_key.side_effect = SystemExit("worker stopped")
        with self.assertRaises(SystemExit):
            await self.create(key)
        await self.db.rollback()  # only what was saved counts
        self.keys.verify_key.side_effect = None

    async def ten_minutes_pass(self):
        for row in (await self.db.scalars(select(WalletCreationRequest))).all():
            row.updated_at = datetime.now(timezone.utc) - timedelta(minutes=11)
        await self.db.commit()

    async def test_the_wallet_turns_active_in_the_same_save_as_its_request_succeeds(self):
        real_commit = AsyncSession.commit

        async def then_stop_once_active(session):
            await real_commit(session)
            if await session.scalar(select(Wallet.status)) == WalletStatus.ACTIVE:
                raise SystemExit("worker stopped")
        with patch.object(AsyncSession, "commit", then_stop_once_active), self.assertRaises(SystemExit):
            await self.create()
        await self.db.rollback()
        self.assertEqual(await self.statuses(), ["succeeded"])
        result = await self.create()  # the client's retry gets the wallet
        self.assertEqual((result.wallet_id, result.external_wallet_address), ((await self.wallet()).id, "0xnew"))

    async def test_a_request_its_stopped_worker_left_in_progress_is_finished_by_a_later_retry(self):
        await self.stopped_while_verifying()
        with self.assertRaisesRegex(ToroForgeValidationError, "already in progress"):
            await self.create()  # it may still be running: left alone
        await self.ten_minutes_pass()
        result = await self.create()
        wallet = await self.wallet()
        self.assertEqual((result.wallet_id, wallet.status), (wallet.id, WalletStatus.ACTIVE))
        self.assertEqual(await self.statuses(), ["succeeded"])
        self.keys.create_keystore.assert_awaited_once()  # nothing done already is done again
        self.tns.set_name.assert_awaited_once()

    async def test_a_retry_that_takes_a_request_over_holds_it_for_another_ten_minutes(self):
        await self.stopped_while_verifying()
        await self.ten_minutes_pass()
        await self.stopped_while_verifying()  # the retry that took it over stops too
        with self.assertRaisesRegex(ToroForgeValidationError, "already in progress"):
            await self.create()

    async def test_a_request_whose_wallet_another_request_finished_ends_with_that_wallet(self):
        await self.stopped_while_verifying("click-1")
        await self.create("click-2")  # a new click finished the same wallet
        await self.ten_minutes_pass()
        result = await self.create("click-1")
        self.assertEqual(result.wallet_id, (await self.wallet()).id)
        self.assertEqual(await self.statuses(), ["succeeded", "succeeded"])
        self.keys.create_keystore.assert_awaited_once()

    async def test_a_request_whose_clinic_got_a_wallet_under_another_name_fails(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeWalletCreationError
        await self.stopped_while_verifying()
        wallet = await self.wallet()
        wallet.status, wallet.external_wallet_username = WalletStatus.ACTIVE, "another"
        await self.db.commit()
        await self.ten_minutes_pass()
        with self.assertRaisesRegex(ToroForgeWalletCreationError, "already exists"):
            await self.create()
        self.assertEqual(await self.statuses(), ["failed"])


class FundingPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db,self.engine=await local_session()
        self.wallet=Wallet(id=uuid4(),clinic_id=uuid4(),wallet_type=WalletType.CLINIC,status=WalletStatus.ACTIVE,
            external_wallet_address="0xabc",kyc_verified=True,currency="USD",cached_balance_minor=0)
        self.db.add(self.wallet);await self.db.commit()
        self.wallet_id=self.wallet.id
        self.client=SimpleNamespace(initialize_payment=AsyncMock(return_value={"result":True,"data":[{"TX_ID":"TX1"}]}),
            # Toronet's real wallet balance (getaddrbalance); 10 USD has arrived.
            get_address_balance=AsyncMock(return_value={"result":True,"bal_dollar":"10"}))
        self.client.client=SimpleNamespace(config=SimpleNamespace(admin="test",adminpwd="test"))
        self.service=ToroForgeFundingService(self.db,self.client)
        self.cache=patch("app.services.billing.funding_service.invalidate_billing_scope");self.cache.start()
    async def asyncTearDown(self):self.cache.stop();await close_local_session(self.db,self.engine)
    async def initialize(self,key="one",amount="10",wallet_id=None):
        return await self.service.initialize_wallet_funding(wallet_id=wallet_id or self.wallet.id,request_id=key,amount=amount,
            currency="USD",payment_type="card",success_url="https://example.com/ok",cancel_url="https://example.com/no",
            started_by=FUMISYNC)
    async def test_key_reuse_is_scoped_and_request_bound(self):
        first=await self.initialize()
        self.assertEqual(first["payment_transaction_id"],(await self.initialize())["payment_transaction_id"])
        with self.assertRaises(ToroForgeValidationError):await self.initialize(amount="20")
        second=Wallet(id=uuid4(),clinic_id=uuid4(),wallet_type=WalletType.CLINIC,status=WalletStatus.ACTIVE,
            external_wallet_address="0xsecond",kyc_verified=True,currency="USD")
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
    async def test_timeout_cannot_be_repeated_with_different_key(self):
        self.client.initialize_payment.side_effect=TimeoutError("unknown")
        with self.assertRaises(TimeoutError):await self.initialize()
        self.assertEqual((await self.initialize())["status"],"pending")
        with self.assertRaises(ReconciliationRequired):await self.initialize(key="another")
        self.client.initialize_payment.assert_awaited_once()
    async def test_successful_lookup_credits_once_without_settlement_configuration(self):
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment=(await self.db.scalars(select(PaymentTransaction))).one()
        evidence={"result":True,"data":[{"TX_ID":"TX1","TX_Currency":"USD","TX_Address":"0xabc","TX_Amount":"10"}]}
        self.client.get_payment_by_txid=AsyncMock(return_value=evidence)
        for _ in range(2):
            result=await self.service.verify_wallet_deposit(wallet_id=self.wallet.id,
                payment_transaction_id=payment.id,txid="TX1",checked_by=FUMISYNC)
            self.assertEqual(result["status"],"succeeded")
        self.assertEqual(self.wallet.cached_balance_minor,1000)
        self.assertNotIn("provider_response",payment.details)
        self.assertEqual(decode_json_secret(payment.details["provider_response_encrypted"])["result"],True)

    async def test_unsuccessful_lookup_never_credits(self):
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment=(await self.db.scalars(select(PaymentTransaction))).one()
        # Capture ids once: each rejection rolls back, which expires the loaded rows.
        payment_id,wallet_id=payment.id,self.wallet.id
        record={"TX_ID":"TX1","TX_Currency":"USD","TX_Address":"0xabc","TX_Amount":"10"}
        for flag in (False,None,"true"):
            self.client.get_payment_by_txid=AsyncMock(return_value={"result":flag,"data":[record]})
            with self.assertRaises(ToroForgeValidationError):
                await self.service.verify_wallet_deposit(wallet_id=wallet_id,payment_transaction_id=payment_id,txid="TX1",
                                                         checked_by=FUMISYNC)
            with self.assertRaises(ToroForgeValidationError):
                await self.service.record_verified_funding_success(by=FUMISYNC,payment_transaction_id=payment_id,
                    provider_response={"result":flag,"matched_record":record},onchain_balance_minor=1000)
            await self.db.refresh(self.wallet)
            self.assertEqual(self.wallet.cached_balance_minor,0)


    def lookup_finds(self,*payments):
        # getfiattransactions_txid: ToroForge returns the record for whichever txid is asked.
        records={p["txid"]:{"TX_ID":p["txid"],"TX_Currency":"USD","TX_Address":"0xabc","TX_Amount":p["amount"]} for p in payments}
        async def lookup(*,admin,adminpwd,txid):
            return {"result":True,"data":[records[txid]]}
        self.client.get_payment_by_txid=AsyncMock(side_effect=lookup)
    async def verify(self,payment_id,txid):
        # The wallet id comes from the URL in the API; a refused attempt's rollback expires self.wallet.
        return await self.service.verify_wallet_deposit(wallet_id=self.wallet_id,payment_transaction_id=payment_id,txid=txid,
                                                        checked_by=FUMISYNC)
    async def test_a_deposit_is_credited_only_once_it_shows_in_the_toronet_balance(self):
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment_id=(await self.db.scalars(select(PaymentTransaction))).one().id
        self.lookup_finds({"txid":"TX1","amount":"10"})
        self.client.get_address_balance.return_value={"result":True,"bal_dollar":"0"}  # gateway says paid, money not there yet
        with self.assertRaisesRegex(ToroForgeValidationError,"does not show this deposit yet"):
            await self.verify(payment_id,"TX1")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,0)
        self.client.get_address_balance.return_value={"result":True,"bal_dollar":"10"}  # now it has arrived
        self.assertEqual((await self.verify(payment_id,"TX1"))["status"],"succeeded")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,1000)
    async def test_two_deposits_cannot_both_be_credited_from_one_arrival(self):
        from app.models.entities import PaymentTransaction
        await self.initialize(key="one")
        self.client.initialize_payment.return_value={"result":True,"data":[{"TX_ID":"TX2"}]}
        await self.initialize(key="two")
        payments={p.external_payment_id:p.id for p in (await self.db.scalars(select(PaymentTransaction))).all()}
        self.lookup_finds({"txid":"TX1","amount":"10"},{"txid":"TX2","amount":"10"})
        # Only one $10 has reached the wallet so far.
        self.assertEqual((await self.verify(payments["TX1"],"TX1"))["status"],"succeeded")
        with self.assertRaisesRegex(ToroForgeValidationError,"does not show this deposit yet"):
            await self.verify(payments["TX2"],"TX2")
        self.client.get_address_balance.return_value={"result":True,"bal_dollar":"20"}  # the second one arrives
        self.assertEqual((await self.verify(payments["TX2"],"TX2"))["status"],"succeeded")
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,2000)
    async def test_crediting_directly_without_the_toronet_balance_is_refused(self):
        from app.models.entities import PaymentTransaction
        await self.initialize()
        payment_id=(await self.db.scalars(select(PaymentTransaction))).one().id
        record={"TX_ID":"TX1","TX_Currency":"USD","TX_Address":"0xabc","TX_Amount":"10"}
        with self.assertRaisesRegex(ToroForgeValidationError,"does not show this deposit yet"):
            await self.service.record_verified_funding_success(by=FUMISYNC,payment_transaction_id=payment_id,
                provider_response={"result":True,"matched_record":record},onchain_balance_minor=None)
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor,0)


class DatabaseInvariantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):self.db,self.engine=await local_session()
    async def asyncTearDown(self):await close_local_session(self.db,self.engine)
    async def test_multiple_clinic_wallets_allowed_but_second_treasury_rejected(self):
        from sqlalchemy.exc import IntegrityError
        dso=uuid4()
        self.db.add_all([Wallet(id=uuid4(),dso_id=dso,clinic_id=uuid4(),wallet_type=WalletType.CLINIC),
                         Wallet(id=uuid4(),dso_id=dso,clinic_id=uuid4(),wallet_type=WalletType.CLINIC),
                         Wallet(id=uuid4(),dso_id=dso,wallet_type=WalletType.DSO_TREASURY)])
        await self.db.commit()
        self.db.add(Wallet(id=uuid4(),dso_id=dso,wallet_type=WalletType.DSO_TREASURY))
        with self.assertRaises(IntegrityError):await self.db.commit()
        await self.db.rollback()
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(Wallet)),3)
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
