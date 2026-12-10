"""A top-up nobody finished paying is settled by the worker (owner, 2026-12-10).

Someone pressed Add money and ToroForge sent back its transaction id and a checkout link, but
the payment never came back to us: ToroForge's card service was down for maintenance, or the
tab was closed. Before this, the top-up stayed "Pending" for good. Now the worker's sweep asks
ToroForge about it:

- paid, and Toronet shows the money in the wallet: added, with the receipt, as if the payer had
  come back from the checkout;
- still no payment an hour after it started (the owner's choice): closed as expired, no money
  taken, and whoever started it is told in the bell;
- ToroForge not answering, or a payment that is there but not yet on Toronet: asked again later,
  never expired;
- paid after it expired: still added (an expired top-up is watched for a week).

ToroForge's answers here are shaped as it really sends them (test_toroforge_replies): the lookup
says "result": false whatever it found, and an unpaid payment is a record with nothing paid.
"""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select

from app.infrastructure.providers.toroforge.exceptions import (ToroForgeError, ToroForgeHTTPError,
                                                               ToroForgeTimeoutError, ToroForgeValidationError)
from app.models.entities import (Audit_logs, LedgerStatus, OutboundEmail, PaymentTransaction,
                                 PaymentTransactionStatus, UserNotification, Wallet, WalletLedgerEntry)
from app.security.encryption import hash_lookup
from app.services.audit_logs import person
from app.services.billing import top_up_confirmation as top_ups
from app.services.billing_service import to_ledger_row
from test_clinic_team import setUpModule, tearDownModule  # noqa: F401 (the module's guard)
from test_funding_receipts import FundingReceiptTestCase

NOT_FOUND = {"result": True, "data": []}


def record(wallet, **changes):
    """TX1 as ToroForge's lookup shows it: $500.00 for the wallet, paid unless changed."""
    return {"TX_ID": "TX1", "TX_Currency": "usd", "TX_Address": wallet.external_wallet_address, "TX_AmountToken": 500,
            "TX_Amount": 51393, "TX_Fee": 1393, "TX_StatusID": 1, "TX_Approved": 1, "TX_PaidAmount": 51393,
            "ChainTXID": None, **changes}


def unpaid(wallet):
    return record(wallet, TX_StatusID=0, TX_Approved=0, TX_PaidAmount=0)


def looked_up(*records):
    return {"result": False, "status": 0, "data": list(records), "message": "fiat transactions for 'TX1' has been queried"}


class TopUpTestCase(FundingReceiptTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dropped = AsyncMock()  # the wallet pages' cache, dropped once an expiry is saved
        active = patch.object(top_ups, "invalidate_billing_scope", self.dropped)
        active.start()
        self.addCleanup(active.stop)

    async def start(self, wallet, payer, *, hours_ago: float = 1.0) -> UUID:
        """A top-up whose checkout link came back (ToroForge's id TX1), started hours_ago."""
        started = await self.service(wallet).initialize_wallet_funding(
            wallet_id=wallet.id, request_id=f"fund-{uuid4()}", amount="500", currency="USD", payment_type="card",
            success_url="https://example.com/ok", cancel_url="https://example.com/no", started_by=person(payer))
        payment_id = UUID(started["payment_transaction_id"])
        await self.age(payment_id, hours_ago)
        return payment_id

    async def age(self, payment_id: UUID, hours_ago: float) -> None:
        payment = await self.db.get(PaymentTransaction, payment_id)
        payment.created_at = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        await self.db.commit()

    def toroforge(self, wallet, *, answer=None, onchain_extra: float = 500.0, error: Exception | None = None):
        """What ToroForge says about TX1. By default: paid, $500 into this wallet, on Toronet."""
        lookup = AsyncMock(side_effect=error) if error else AsyncMock(
            return_value=answer if answer is not None else looked_up(record(wallet)))
        return SimpleNamespace(
            get_payment_by_txid=lookup,
            get_address_balance=AsyncMock(return_value={
                "result": True, "bal_dollar": f"{wallet.cached_balance_minor / 100 + onchain_extra:.2f}"}),
            client=SimpleNamespace(config=SimpleNamespace(admin="test", adminpwd="test")))

    async def payment(self, payment_id):
        return await self.db.get(PaymentTransaction, payment_id, populate_existing=True)

    async def ledger(self, payment_id):
        return await self.db.scalar(select(WalletLedgerEntry).where(
            WalletLedgerEntry.reference_type == "payment_transaction",
            WalletLedgerEntry.reference_id == str(payment_id)).execution_options(populate_existing=True))

    async def balance(self, wallet):
        await self.db.refresh(wallet)  # a rolled-back check leaves it expired
        return wallet.cached_balance_minor

    async def settle(self, payments, **kwargs):
        return await top_ups.settle(self.db, payments, **kwargs)


class StartTests(TopUpTestCase):
    async def test_the_id_toroforge_sends_as_txid_is_saved(self):
        payment_id = await self.start(self.treasury, self.bisi)
        payment, ledger = await self.payment(payment_id), await self.ledger(payment_id)
        self.assertEqual((payment.external_payment_id, ledger.external_transaction_id), ("TX1", "TX1"))

    async def test_a_start_without_an_id_fails_at_once_and_another_can_start(self):
        """No id means ToroForge did not take the payment (owner): failed now, no link given."""
        service = self.service(self.treasury)
        service.payment_client.initialize_payment.return_value = {"result": True, "url": "https://checkout.example/pay"}
        with self.assertRaisesRegex(ToroForgeError, "Nothing was charged") as raised:
            await service.initialize_wallet_funding(
                wallet_id=self.treasury.id, request_id="fund-no-id", amount="500", currency="USD", payment_type="card",
                success_url="https://example.com/ok", cancel_url="https://example.com/no", started_by=person(self.bisi))
        self.assertNotIsInstance(raised.exception, ToroForgeValidationError)  # 502: ToroForge's fault, not the form's
        payment = await self.db.scalar(select(PaymentTransaction).execution_options(populate_existing=True))
        self.assertEqual((payment.status, payment.external_payment_id), (PaymentTransactionStatus.FAILED, None))
        self.assertEqual((await self.ledger(payment.id)).status, LedgerStatus.FAILED)
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_failed"))).all()
        self.assertIn("did not return", row.summary)
        # Nothing is left waiting, so the wallet can start another at once.
        self.assertEqual(await top_ups.due(self.db, now=datetime.now(timezone.utc) + timedelta(hours=2)), [])
        await self.start(self.treasury, self.bisi)


    async def test_a_start_toroforge_did_not_answer_fails_at_once_and_another_can_start(self):
        """No answer, a server error, anything but a link: nobody got a link, so nobody can pay it
        (owner, 2026-12-10). Failed now, not held for an hour while the wallet waits."""
        for n, error in enumerate((ToroForgeTimeoutError("no answer"), ToroForgeHTTPError("502 from ToroForge"),
                                   RuntimeError("connection dropped"))):
            with self.subTest(error=type(error).__name__):
                service = self.service(self.treasury)
                service.payment_client.initialize_payment.side_effect = error
                with self.assertRaises(type(error)):
                    await service.initialize_wallet_funding(
                        wallet_id=self.treasury.id, request_id=f"fund-silent-{n}", amount="500", currency="USD",
                        payment_type="card", success_url="https://example.com/ok", cancel_url="https://example.com/no",
                        started_by=person(self.bisi))
                payment = await self.db.scalar(select(PaymentTransaction).where(
                    PaymentTransaction.idempotency_key == f"funding:{self.treasury.id}:{hash_lookup(f'fund-silent-{n}')}")
                    .execution_options(populate_existing=True))
                self.assertEqual((payment.status, payment.failure_reason),
                                 (PaymentTransactionStatus.FAILED, "ToroForge did not answer, so no payment link was given"))
                self.assertEqual((await self.ledger(payment.id)).status, LedgerStatus.FAILED)
        self.assertEqual(len((await self.db.scalars(select(Audit_logs).where(
            Audit_logs.action == "funding_failed"))).all()), 3)
        await self.start(self.treasury, self.bisi)  # never blocked


class PayersCheckTests(TopUpTestCase):
    async def test_an_unpaid_payment_is_not_added_and_the_payer_is_told_why(self):
        payment_id = await self.start(self.treasury, self.bisi)
        service = self.service(self.treasury)
        service.payment_client.get_payment_by_txid.return_value = looked_up(unpaid(self.treasury))
        with self.assertRaisesRegex(ToroForgeValidationError, "not been paid yet"):
            await service.verify_wallet_deposit(wallet_id=self.treasury.id, payment_transaction_id=payment_id,
                                                txid="TX1", checked_by=person(self.bisi))
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.balance(self.treasury), 20000)


class PaidTests(TopUpTestCase):
    async def test_a_paid_top_up_nobody_came_back_to_check_is_added(self):
        payment_id = await self.start(self.treasury, self.bisi)
        counts = await self.settle(self.toroforge(self.treasury))
        self.assertEqual(counts, {"added": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual((await self.ledger(payment_id)).status, LedgerStatus.POSTED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        # The same receipt and notices as when the payer checks it themselves.
        self.assertEqual([to for to, kind, _ in await self.emails()], ["bisi@clinic.example"])
        self.assertEqual(await self.notified(), ["dayo", "tola"])

    async def test_paid_but_not_yet_on_toronet_waits_and_is_never_expired(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        counts = await self.settle(self.toroforge(self.treasury, onchain_extra=0))
        self.assertEqual(counts, {"waiting": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.balance(self.treasury), 20000)

    async def test_a_record_that_does_not_match_is_left_for_a_person(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        wrong = looked_up(record(self.treasury, TX_Address="0xsomeoneelse"))
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            counts = await self.settle(self.toroforge(self.treasury, answer=wrong))
        self.assertEqual(counts, {"needs a person": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)


class ExpiryTests(TopUpTestCase):
    async def test_unpaid_for_less_than_an_hour_it_waits(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.75)
        self.assertEqual(await self.settle(self.toroforge(self.treasury, answer=looked_up(unpaid(self.treasury)))),
                         {"waiting": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.notified(), [])

    async def test_unpaid_after_an_hour_it_expires_and_whoever_started_it_is_told(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        payments = self.toroforge(self.treasury, answer=looked_up(unpaid(self.treasury)))
        self.assertEqual(await self.settle(payments), {"expired": 1})
        payments.get_address_balance.assert_not_awaited()  # ToroForge says unpaid: nothing to look for on Toronet

        payment, ledger = await self.payment(payment_id), await self.ledger(payment_id)
        self.assertEqual(payment.status, PaymentTransactionStatus.CANCELED)
        self.assertEqual(ledger.status, LedgerStatus.FAILED)
        self.assertEqual(payment.failure_reason, top_ups.EXPIRED)
        self.assertEqual(await self.balance(self.treasury), 20000)  # no money moved
        # Only the person who started it: nobody else was waiting for it.
        self.assertEqual(await self.notices(self.bisi), [(
            "top_up_expired",
            "No money was taken: your top-up of $500.00 to the DSO's wallet expired, as no payment reached "
            "ToroForge within an hour. You can start a new one.", self.dso.id, None, None)])
        self.assertEqual(await self.notified(), ["bisi"])
        self.assertEqual(await self.emails(), [])
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_expired"))).all()
        self.assertEqual(row.summary, "Adding 500.00 USD to the DSO's wallet expired: no payment reached ToroForge "
                                      "within an hour. No money was taken.")
        # The wallet's activity says so in its own word.
        self.assertEqual(to_ledger_row(entry=ledger, wallet=self.treasury).status, "expired")

    async def test_a_stand_alone_clinics_expired_top_up_points_at_its_wallet(self):
        await self.start(self.lagoon_wallet, self.ada, hours_ago=1.5)
        await self.settle(self.toroforge(self.lagoon_wallet, answer=looked_up(unpaid(self.lagoon_wallet))))
        [(kind, message, dso_id, clinic_id, _)] = await self.notices(self.ada)
        self.assertEqual((kind, dso_id, clinic_id), ("top_up_expired", None, self.lagoon.id))
        self.assertIn("to Lagoon's wallet expired", message)

    async def test_toroforge_finding_nothing_counts_as_no_payment(self):
        await self.start(self.treasury, self.bisi, hours_ago=1.5)
        self.assertEqual(await self.settle(self.toroforge(self.treasury, answer=NOT_FOUND)), {"expired": 1})

    async def test_toroforge_saying_it_cannot_find_it_counts_as_no_payment(self):
        await self.start(self.treasury, self.bisi, hours_ago=1.5)
        refused = {"result": False, "message": "No transaction found"}
        self.assertEqual(await self.settle(self.toroforge(self.treasury, answer=refused)), {"expired": 1})

    async def test_toroforge_not_answering_never_expires_it(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            counts = await self.settle(self.toroforge(self.treasury, error=TimeoutError("down")))
        self.assertEqual(counts, {"error": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_a_top_up_someone_checked_meanwhile_is_left_alone(self):
        """The payer came back and it was added while the sweep was asking ToroForge."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.service(self.treasury).verify_wallet_deposit(
            wallet_id=self.treasury.id, payment_transaction_id=payment_id, txid="TX1", checked_by=person(self.bisi))
        self.assertEqual(await top_ups.check(self.db, payment_id,
                                             self.toroforge(self.treasury, answer=looked_up(unpaid(self.treasury)))),
                         "settled")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)

    async def test_young_top_ups_and_finished_ones_are_not_asked_about(self):
        young = await self.start(self.treasury, self.bisi, hours_ago=0.05)  # 3 minutes: still on the checkout
        payments = self.toroforge(self.treasury, answer=looked_up(unpaid(self.treasury)))
        self.assertEqual(await self.settle(payments), {})
        payments.get_payment_by_txid.assert_not_awaited()
        self.assertFalse(await top_ups.any_due(self.db))
        await self.age(young, 0.5)
        self.assertTrue(await top_ups.any_due(self.db))


class LateTests(TopUpTestCase):
    async def expired(self, wallet, payer):
        payment_id = await self.start(wallet, payer, hours_ago=1.5)
        await self.settle(self.toroforge(wallet, answer=looked_up(unpaid(wallet))))
        await self.db.execute(UserNotification.__table__.delete())
        await self.db.commit()
        return payment_id

    async def test_paid_after_it_expired_it_is_still_added(self):
        payment_id = await self.expired(self.treasury, self.bisi)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual(await self.settle(self.toroforge(self.treasury), now=later), {"arrived late": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual((await self.ledger(payment_id)).status, LedgerStatus.POSTED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        self.assertEqual([to for to, _, _ in await self.emails()], ["bisi@clinic.example"])
        self.assertEqual(await self.notified(), ["dayo", "tola"])
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_arrived_late"))).all()
        self.assertIn("arrived after it expired", row.summary)

    async def test_an_expired_top_up_is_asked_about_at_most_once_an_hour_for_a_week(self):
        await self.expired(self.treasury, self.bisi)
        payments = self.toroforge(self.treasury, answer=looked_up(unpaid(self.treasury)))
        now = datetime.now(timezone.utc)
        self.assertEqual(await self.settle(payments, now=now + timedelta(minutes=30)), {})
        self.assertEqual(await self.settle(payments, now=now + timedelta(hours=2)), {"still expired": 1})
        self.assertEqual(await self.settle(payments, now=now + timedelta(hours=2, minutes=20)), {})
        self.assertEqual(await self.settle(payments, now=now + timedelta(days=8)), {})
        self.assertEqual(payments.get_payment_by_txid.await_count, 1)


class WorkerTests(TopUpTestCase):
    async def test_the_sweep_settles_top_ups_with_the_other_stuck_actions(self):
        from app.infrastructure.workers import stuck_actions
        payment_id = await self.start(self.treasury, self.bisi)
        payments = self.toroforge(self.treasury)

        class Checks:
            def __init__(self, db):
                self.payments = payments

        session = AsyncMock()
        session.__aenter__.return_value = self.db
        with patch.object(stuck_actions, "worker_session", return_value=session), \
                patch.object(stuck_actions, "provider_checks", lambda db: _Context(Checks(db))):
            result = await stuck_actions.settle_stuck_actions()
        self.assertEqual(result["top-up added"], 1)
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)


class _Context:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


if __name__ == "__main__":
    unittest.main()
