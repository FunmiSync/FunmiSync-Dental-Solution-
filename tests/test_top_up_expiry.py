"""A top-up nobody finished paying is settled by the worker (owner, 2026-12-10).

Someone pressed Add money and ToroForge sent back its transaction id and a checkout link, but
the payment never came back to us: ToroForge's card service was down for maintenance, or the
tab was closed. Before this, the top-up stayed "Pending" for good. Now the worker's sweep asks
ToroForge about it:

- paid, and minted into FumiSync's project wallet (the record shows its chain transaction): added,
  with the receipt, as if the payer had come back from the checkout;
- still no payment an hour after it started (the owner's choice): closed as expired, no money
  taken, and whoever started it is told in the bell;
- ToroForge not answering, or a payment that is there but not yet minted: asked again later,
  never expired;
- paid after it expired: still added (an expired top-up is watched for a week).

ToroForge's answers here are shaped as it really sends them (test_toroforge_replies): the lookup
says "result": false whatever it found, and an unpaid payment is a record with nothing paid.
"""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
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
from app.services.billing.funding_service import cancel_key
from app.services.billing.project_wallet import pay_to_address
from app.services.billing_service import to_ledger_row
from app.services.errors import NotFound, PermissionDenied
from test_clinic_team import setUpModule, tearDownModule  # noqa: F401 (the module's guard)
from test_funding_receipts import FundingReceiptTestCase
import toroforge_shapes as shapes

NOT_FOUND = {"result": True, "data": []}


def record(**changes):
    """TX1 as ToroForge's lookup shows it once paid (toroforge_shapes): the $500.00 asked for (fees
    are off here) minted into FumiSync's project wallet, ToroForge's fee $13.93, unless changed."""
    return shapes.paid_record(address=pay_to_address(), asked="500.00", toroforge_fee="13.93", **changes)


def line(**changes):
    """Toronet's line for TX1's money arriving in the project wallet."""
    return shapes.toronet_line(address=pay_to_address(), asked="500.00", toroforge_fee="13.93", **changes)


def unpaid():
    """As the real unpaid record came (test_toroforge_replies): every sign of payment 0, no chain
    transaction."""
    return {**record(), "TX_ChainTXID": None, "TX_StatusID": 0, "TX_Approved": 0, "TX_PaidAmount": 0}


NOT_MINTED = {"TX_ChainTXID": ""}  # paid at checkout, not yet minted into the project wallet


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

    def toroforge(self, *, answer=None, error: Exception | None = None, history=None,
                  history_error: Exception | None = None):
        """What ToroForge says about TX1 (by default: paid, minted into the project wallet), and what
        Toronet's history of the project wallet shows (by default: its money)."""
        lookup = AsyncMock(side_effect=error) if error else AsyncMock(
            return_value=answer if answer is not None else looked_up(record()))
        toronet = AsyncMock(side_effect=history_error) if history_error else AsyncMock(
            return_value=[line()] if history is None else history)
        return SimpleNamespace(
            get_payment_by_txid=lookup, get_address_history=toronet,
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

    async def test_both_return_links_name_their_payment(self):
        """Back from ToroForge's checkout, the page must work on the payment it came from, not the
        newest one this browser remembers: someone with two top-ups open would check, or cancel,
        the wrong one."""
        service = self.service(self.treasury)
        started = await service.initialize_wallet_funding(
            wallet_id=self.treasury.id, request_id="fund-links", amount="500", currency="USD", payment_type="card",
            success_url="https://app.example/funding/success", cancel_url="https://app.example/funding/cancel?from=drawer"
                                                                         "&payment=someone-elses",
            started_by=person(self.bisi))
        sent = service.payment_client.initialize_payment.await_args.kwargs
        payment_id = started["payment_transaction_id"]
        self.assertEqual(sent["success_url"], f"https://app.example/funding/success?payment={payment_id}")
        # Whatever else the link carries is kept; a payment it named is replaced by its own.
        self.assertEqual(sent["cancel_url"], f"https://app.example/funding/cancel?from=drawer&payment={payment_id}"
                                             f"&key={cancel_key(UUID(payment_id))}")

    async def test_the_cancel_link_carries_a_key_for_its_own_payment(self):
        """ToroForge brings the payer back in a new tab, which may not be logged in (owner,
        2026-12-12): the cancel link's key lets that page cancel this top-up, and only this one.
        The success link carries none: money is only ever added on ToroForge's word."""
        service = self.service(self.treasury)
        started = await service.initialize_wallet_funding(
            wallet_id=self.treasury.id, request_id="fund-key", amount="500", currency="USD", payment_type="card",
            success_url="https://app.example/funding/success", cancel_url="https://app.example/funding/cancel?key=old",
            started_by=person(self.bisi))
        sent = service.payment_client.initialize_payment.await_args.kwargs
        payment_id = UUID(started["payment_transaction_id"])
        [key] = parse_qs(urlsplit(sent["cancel_url"]).query)["key"]  # one key: a key the link had is replaced
        self.assertEqual((len(key), key), (32, cancel_key(payment_id)))
        self.assertNotEqual(key, cancel_key(uuid4()))  # each top-up's own
        self.assertNotIn("key", parse_qs(urlsplit(sent["success_url"]).query))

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
        service.payment_client.get_payment_by_txid.return_value = looked_up(unpaid())
        with self.assertRaisesRegex(ToroForgeValidationError, "not been paid yet"):
            await service.verify_wallet_deposit(wallet_id=self.treasury.id, payment_transaction_id=payment_id,
                                                txid="TX1", checked_by=person(self.bisi))
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.balance(self.treasury), 20000)


    async def test_paid_by_its_record_it_is_added_only_once_toronet_shows_its_money(self):
        """The first real paid top-up ($3.00, 2026-12-10) was refused with "belongs to a different
        payment" though its money had arrived: its record had none of the fields we looked for. A
        record naming its chain transaction is ToroForge's word; the proof is Toronet's line for that
        transaction into the project wallet, so "I've paid, check it" waits for it."""
        payment_id = await self.start(self.treasury, self.bisi)
        check = dict(wallet_id=self.treasury.id, payment_transaction_id=payment_id, txid="TX1",
                     checked_by=person(self.bisi))
        for history in ([], [line(EV_Value=499.99)], [line(EV_Hash="0x" + "11" * 32)]):
            with self.subTest(history=history):
                service = self.service(self.treasury, history=history)
                with self.assertRaisesRegex(ToroForgeValidationError, "hasn't reached FumiSync's wallet yet"):
                    await service.verify_wallet_deposit(**check)
                service.payment_client.get_address_history.assert_awaited_once_with(address=pay_to_address(),
                                                                                    currency="USD")
                self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
                self.assertEqual(await self.balance(self.treasury), 20000)

        self.assertEqual((await self.service(self.treasury).verify_wallet_deposit(**check))["status"], "succeeded")
        payment = await self.payment(payment_id)
        # ToroForge's fee, in dollars on the paid record, is on the receipt in cents.
        self.assertEqual((payment.status, payment.provider_fee_minor), (PaymentTransactionStatus.SUCCEEDED, 1393))
        self.assertEqual(await self.balance(self.treasury), 70000)

    async def test_checking_one_already_added_answers_from_our_records_without_toroforge(self):
        """The worker added it while the payer was on the checkout; now ToroForge is down. The money
        is in the wallet, so the payer's check says so instead of "couldn't check"."""
        payment_id = await self.start(self.treasury, self.bisi)
        service = self.service(self.treasury)
        check = dict(wallet_id=self.treasury.id, payment_transaction_id=payment_id, checked_by=person(self.bisi))
        first = await service.verify_wallet_deposit(txid="TX1", **check)
        service.payment_client.get_payment_by_txid.reset_mock()
        service.payment_client.get_payment_by_txid.side_effect = ToroForgeTimeoutError("down")

        again = await service.verify_wallet_deposit(txid=" TX1 ", **check)
        service.payment_client.get_payment_by_txid.assert_not_awaited()
        self.assertEqual({key: again[key] for key in ("payment_transaction_id", "ledger_entry_id", "wallet_id", "status",
                                                      "currency", "txid", "new_cached_balance_minor")},
                         {"payment_transaction_id": first["payment_transaction_id"],
                          "ledger_entry_id": first["ledger_entry_id"], "wallet_id": str(self.treasury.id),
                          "status": "succeeded", "currency": "USD", "txid": "TX1", "new_cached_balance_minor": 70000})
        self.assertEqual(again["provider_response"]["matched_record"]["TX_ID"], "TX1")
        self.assertEqual(await self.balance(self.treasury), 70000)  # added once
        # Another payment's id is still refused: our records answer only for this payment.
        with self.assertRaisesRegex(ToroForgeValidationError, "does not match"):
            await service.verify_wallet_deposit(txid="TX2", **check)


class PaidTests(TopUpTestCase):
    async def test_a_paid_top_up_nobody_came_back_to_check_is_added(self):
        payment_id = await self.start(self.treasury, self.bisi)
        counts = await self.settle(self.toroforge())
        self.assertEqual(counts, {"added": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual((await self.ledger(payment_id)).status, LedgerStatus.POSTED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        # The same receipt and notices as when the payer checks it themselves.
        self.assertEqual([to for to, kind, _ in await self.emails()], ["bisi@clinic.example"])
        self.assertEqual(await self.notified(), ["dayo", "tola"])

    async def test_paid_but_not_yet_minted_waits_and_is_never_expired(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        counts = await self.settle(self.toroforge(answer=looked_up(record(**NOT_MINTED))))
        self.assertEqual(counts, {"waiting": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.balance(self.treasury), 20000)

    async def test_paid_by_its_record_but_not_on_toronet_yet_it_waits(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.5)
        for history in ([], [line(EV_Value=499.99)], [line(EV_Hash="0x" + "11" * 32)],
                        [line(EV_To="0x" + "99" * 20)]):
            with self.subTest(history=history):
                payments = self.toroforge(history=history)
                self.assertEqual(await self.settle(payments), {"waiting": 1})
                payments.get_address_history.assert_awaited_once_with(address=pay_to_address(), currency="USD")
                self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
                self.assertEqual(await self.balance(self.treasury), 20000)
        self.assertEqual(await self.settle(self.toroforge()), {"added": 1})  # now Toronet shows it
        self.assertEqual(await self.balance(self.treasury), 70000)

    async def test_paid_by_its_record_but_not_on_toronet_after_an_hour_it_is_left_for_a_person(self):
        """Never expired: ToroForge says the card was charged. Our team is told in the log."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            self.assertEqual(await self.settle(self.toroforge(history=[])), {"needs a person": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.notified(), [])

    async def test_toronet_not_answering_never_expires_it(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            counts = await self.settle(self.toroforge(history_error=ToroForgeTimeoutError("down")))
        self.assertEqual(counts, {"error": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_a_record_that_does_not_match_is_left_for_a_person(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        wrong = looked_up(record(TX_Address="0xsomeoneelse"))
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            counts = await self.settle(self.toroforge(answer=wrong))
        self.assertEqual(counts, {"needs a person": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)


class DeepHistoryTests(TopUpTestCase):
    """Review, 2026-12-16: only Toronet's newest 100 lines of the project wallet were read, and it
    takes every clinic's top-ups: a payment checked late was past them."""

    def history(self, *, found_at: int | None):
        """The project wallet's history, newest first, its line found_at lines down (None: never)."""
        others = [line(EV_Hash="0x" + f"{n:064x}") for n in range(1, 20_001)]

        async def read(*, address, currency, count=100):
            rows = list(others)
            if found_at is not None:
                rows.insert(found_at, line())
            return rows[:count]
        return AsyncMock(side_effect=read)

    async def test_a_payment_past_the_newest_lines_is_found_deeper(self):
        payment_id = await self.start(self.treasury, self.bisi)
        payments = self.toroforge()
        payments.get_address_history = self.history(found_at=450)
        self.assertEqual(await self.settle(payments), {"added": 1})
        self.assertEqual([call.kwargs.get("count") for call in payments.get_address_history.await_args_list],
                         [None, 1000])  # the newest 100 (the client's default), then 1000
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)

    async def test_a_history_read_to_its_end_without_it_is_not_there(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.5)
        payments = self.toroforge(history=[line(EV_Hash="0x" + "11" * 32)] * 40)  # shorter than asked: all of it
        self.assertEqual(await self.settle(payments), {"waiting": 1})
        payments.get_address_history.assert_awaited_once()
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_older_than_the_deepest_read_decides_nothing(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        payments = self.toroforge()
        payments.get_address_history = self.history(found_at=None)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            self.assertEqual(await self.settle(payments), {"error": 1})  # asked again, never expired
        self.assertEqual([call.kwargs.get("count") for call in payments.get_address_history.await_args_list],
                         [None, 1000, 10000])
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)


class FairTurnTests(TopUpTestCase):
    async def test_the_least_recently_asked_go_first_never_asked_first_of_all(self):
        # Review, 2026-12-16: oldest first, the ones that never settle were always asked first.
        stuck = await self.start(self.treasury, self.bisi, hours_ago=5)
        (await self.payment(stuck)).external_payment_id = "TX0"  # the fake gives each start TX1
        await self.db.commit()
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            await self.settle(self.toroforge())  # left for a person: asked, and still pending
        new = await self.start(self.treasury, self.bisi, hours_ago=0.5)
        self.assertEqual(await top_ups.due(self.db), [new, stuck])
        self.assertIn("looked_at", (await self.payment(stuck)).details)

class ExpiryTests(TopUpTestCase):
    async def test_unpaid_for_less_than_an_hour_it_waits(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.75)
        self.assertEqual(await self.settle(self.toroforge(answer=looked_up(unpaid()))),
                         {"waiting": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.notified(), [])

    async def test_unpaid_after_an_hour_it_expires_and_whoever_started_it_is_told(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        payments = self.toroforge(answer=looked_up(unpaid()))
        self.assertEqual(await self.settle(payments), {"expired": 1})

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
        await self.settle(self.toroforge(answer=looked_up(unpaid())))
        [(kind, message, dso_id, clinic_id, _)] = await self.notices(self.ada)
        self.assertEqual((kind, dso_id, clinic_id), ("top_up_expired", None, self.lagoon.id))
        self.assertIn("to Lagoon's wallet expired", message)

    async def test_toroforge_finding_nothing_counts_as_no_payment(self):
        await self.start(self.treasury, self.bisi, hours_ago=1.5)
        self.assertEqual(await self.settle(self.toroforge(answer=NOT_FOUND)), {"expired": 1})

    async def test_an_answer_without_records_never_expires_it(self):
        """ToroForge's API in maintenance answers with a message and no records. That is no answer:
        a payer who paid during it would be told their top-up expired, and might pay again."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        for failed in ({"result": False, "message": "No transaction found"}, {"result": False}, {"data": None}):
            with self.subTest(answer=failed):
                with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
                    counts = await self.settle(self.toroforge(answer=failed))
                self.assertEqual(counts, {"error": 1})
                self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.notified(), [])

    async def test_toroforge_not_answering_never_expires_it(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            counts = await self.settle(self.toroforge(error=TimeoutError("down")))
        self.assertEqual(counts, {"error": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_a_top_up_someone_checked_meanwhile_is_left_alone(self):
        """The payer came back and it was added while the sweep was asking ToroForge."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.service(self.treasury).verify_wallet_deposit(
            wallet_id=self.treasury.id, payment_transaction_id=payment_id, txid="TX1", checked_by=person(self.bisi))
        self.assertEqual(await top_ups.check(self.db, payment_id,
                                             self.toroforge(answer=looked_up(unpaid()))),
                         "settled")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)

    async def test_young_top_ups_and_finished_ones_are_not_asked_about(self):
        young = await self.start(self.treasury, self.bisi, hours_ago=0.05)  # 3 minutes: still on the checkout
        payments = self.toroforge(answer=looked_up(unpaid()))
        self.assertEqual(await self.settle(payments), {})
        payments.get_payment_by_txid.assert_not_awaited()
        self.assertFalse(await top_ups.any_due(self.db))
        await self.age(young, 0.5)
        self.assertTrue(await top_ups.any_due(self.db))


class LateTests(TopUpTestCase):
    async def expired(self, wallet, payer):
        payment_id = await self.start(wallet, payer, hours_ago=1.5)
        await self.settle(self.toroforge(answer=looked_up(unpaid())))
        await self.db.execute(UserNotification.__table__.delete())
        await self.db.commit()
        return payment_id

    async def test_paid_after_it_expired_it_is_still_added(self):
        payment_id = await self.expired(self.treasury, self.bisi)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual(await self.settle(self.toroforge(), now=later), {"arrived late": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual((await self.ledger(payment_id)).status, LedgerStatus.POSTED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        self.assertEqual([to for to, _, _ in await self.emails()], ["bisi@clinic.example"])
        self.assertEqual(await self.notified(), ["dayo", "tola"])
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_arrived_late"))).all()
        self.assertIn("arrived after it expired", row.summary)

    async def test_paid_after_it_was_cancelled_it_is_still_added(self):
        """Cancelled on ToroForge's page, then paid from the same link after all: never lost."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        await top_ups.cancel(self.db, payment_id, self.toroforge(answer=looked_up(unpaid())),
                             wallet_id=self.treasury.id, by=self.bisi)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual(await self.settle(self.toroforge(), now=later), {"arrived late": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_arrived_late"))).all()
        self.assertIn("arrived after it was cancelled", row.summary)

    async def test_an_expired_top_up_is_asked_about_at_most_once_an_hour_for_a_week(self):
        await self.expired(self.treasury, self.bisi)
        payments = self.toroforge(answer=looked_up(unpaid()))
        now = datetime.now(timezone.utc)
        self.assertEqual(await self.settle(payments, now=now + timedelta(minutes=30)), {})
        self.assertEqual(await self.settle(payments, now=now + timedelta(hours=2)), {"still expired": 1})
        self.assertEqual(await self.settle(payments, now=now + timedelta(hours=2, minutes=20)), {})
        self.assertEqual(await self.settle(payments, now=now + timedelta(days=8)), {})
        self.assertEqual(payments.get_payment_by_txid.await_count, 1)


class CancelTests(TopUpTestCase):
    """The payer pressed cancel on ToroForge's checkout page, which brings them back to FumiSync
    (owner, 2026-12-10): the top-up closes at once, not after the hour, unless ToroForge already
    has the payment."""

    async def cancel(self, payment_id, payments, *, wallet=None, by=None):
        return await top_ups.cancel(self.db, payment_id, payments, wallet_id=(wallet or self.treasury).id,
                                    by=by or self.bisi)

    async def test_unpaid_it_is_cancelled_at_once(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)  # 3 minutes in
        payments = self.toroforge(answer=looked_up(unpaid()))
        self.assertEqual(await self.cancel(payment_id, payments), "cancelled")

        payment, ledger = await self.payment(payment_id), await self.ledger(payment_id)
        self.assertEqual((payment.status, payment.failure_reason), (PaymentTransactionStatus.CANCELED, top_ups.CANCELLED))
        self.assertEqual(ledger.status, LedgerStatus.FAILED)
        self.assertEqual(to_ledger_row(entry=ledger, wallet=self.treasury).status, "cancelled")
        self.assertEqual(await self.balance(self.treasury), 20000)  # no money moved
        self.assertEqual(await self.notified(), [])  # they are on the page; nobody else was waiting for it
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_cancelled"))).all()
        self.assertEqual((row.summary, row.actor_name),
                         ("Cancelled adding 500.00 USD to the DSO's wallet on ToroForge's checkout page. "
                          "No money was taken.", "bisi"))
        self.dropped.assert_awaited()  # the wallet pages show it at once
        self.assertEqual(await top_ups.due(self.db, now=datetime.now(timezone.utc) + timedelta(minutes=30)), [])

    async def test_toroforge_not_answering_it_is_still_cancelled(self):
        """They left ToroForge's page without paying; a payment that turns up anyway is still added
        by the late check (LateTests)."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            outcome = await self.cancel(payment_id, self.toroforge(error=TimeoutError("down")))
        self.assertEqual(outcome, "cancelled")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.CANCELED)

    async def test_already_paid_it_is_added_not_cancelled(self):
        """Paid in another tab, then cancel pressed in an old one: the money is there, so it is added."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        self.assertEqual(await self.cancel(payment_id, self.toroforge()), "added")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        self.assertEqual((await self.db.scalars(select(Audit_logs).where(
            Audit_logs.action == "funding_cancelled"))).all(), [])

    async def test_paid_but_not_minted_yet_it_stays_pending(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        not_minted = self.toroforge(answer=looked_up(record(**NOT_MINTED)))
        self.assertEqual(await self.cancel(payment_id, not_minted), "pending")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_paid_but_not_on_toronet_yet_it_stays_pending(self):
        """Never cancelled: the card was charged, and its money may arrive any moment."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        for payments in (self.toroforge(history=[]), self.toroforge(history_error=ToroForgeTimeoutError("down"))):
            with self.subTest(history=payments.get_address_history):
                self.assertEqual(await self.cancel(payment_id, payments), "pending")
                self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.balance(self.treasury), 20000)

    async def test_a_record_that_does_not_match_stays_for_a_person(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        wrong = looked_up(record(TX_Address="0xsomeoneelse"))
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            self.assertEqual(await self.cancel(payment_id, self.toroforge(answer=wrong)), "pending")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_one_without_toroforges_id_is_left_to_the_stuck_check(self):
        """Only an API restart mid-start leaves one: the stuck check finds it by the wallet's address."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        (await self.payment(payment_id)).external_payment_id = None
        await self.db.commit()
        payments = self.toroforge()
        self.assertEqual(await self.cancel(payment_id, payments), "pending")
        payments.get_payment_by_txid.assert_not_awaited()
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def renamed(self, payment_id, txid):
        """Every start here gets ToroForge's id TX1, and an id is one payment's only."""
        (await self.payment(payment_id)).external_payment_id = txid
        await self.db.commit()

    async def test_one_already_closed_or_added_says_so_without_asking_toroforge(self):
        unpaid_answer = looked_up(unpaid())
        cancelled = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        await self.cancel(cancelled, self.toroforge(answer=unpaid_answer))
        await self.renamed(cancelled, "TX-A")
        expired = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.settle(self.toroforge(answer=unpaid_answer))
        await self.renamed(expired, "TX-B")
        added = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        await self.service(self.treasury).verify_wallet_deposit(
            wallet_id=self.treasury.id, payment_transaction_id=added, txid="TX1", checked_by=person(self.bisi))

        payments = self.toroforge()
        for payment_id, outcome in ((cancelled, "cancelled"), (expired, "cancelled"), (added, "added")):
            with self.subTest(outcome=outcome):
                self.assertEqual(await self.cancel(payment_id, payments), outcome)
        payments.get_payment_by_txid.assert_not_awaited()
        self.assertEqual(len((await self.db.scalars(select(Audit_logs).where(
            Audit_logs.action == "funding_cancelled"))).all()), 1)

    async def test_only_the_person_who_started_it_can_cancel_it(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        payments = self.toroforge(answer=looked_up(unpaid()))
        with self.assertRaises(PermissionDenied):
            await self.cancel(payment_id, payments, by=self.tola)  # the DSO's admin, but not the payer
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_a_top_up_of_another_wallet_is_not_found(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        with self.assertRaises(NotFound):
            await self.cancel(payment_id, self.toroforge(), wallet=self.lagoon_wallet)


class RouteTestCase(TopUpTestCase):
    """The API itself, with nobody logged in unless a test case logs someone in."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from httpx import ASGITransport
        from main import app
        from app.controllers.billing.dependencies import get_toroforge_funding_service
        from app.infrastructure.database import get_db
        self.payments = self.toroforge(answer=looked_up(unpaid()))
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[get_toroforge_funding_service] = lambda: SimpleNamespace(payment_client=self.payments)
        self.addCleanup(app.dependency_overrides.clear)
        limiter = patch("app.infrastructure.middleware.async_redis", SimpleNamespace(eval=AsyncMock(return_value=1)))
        limiter.start()
        self.addCleanup(limiter.stop)
        # Straight to the app: the tests' guard stops httpx.AsyncClient.send reaching any provider.
        self.app = ASGITransport(app=app)
        self.app_itself = app


class CancelRouteTests(RouteTestCase):
    """POST /toroforge/wallets/{wallet}/funding/{payment}/cancel, as the "Payment cancelled" page calls it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from app.security import oauth2
        self.signed_in = self.bisi
        self.app_itself.dependency_overrides[oauth2.get_current_user] = lambda: self.signed_in

    async def post(self, payment_id):
        from httpx import Request
        response = await self.app.handle_async_request(
            Request("POST", f"http://test/toroforge/wallets/{self.treasury.id}/funding/{payment_id}/cancel"))
        await response.aread()
        return response

    async def test_the_payer_cancels_it(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        response = await self.post(payment_id)
        self.assertEqual((response.status_code, response.json()),
                         (200, {"payment_transaction_id": str(payment_id), "outcome": "cancelled",
                                "message": "Top-up cancelled; no money was taken"}))

    async def test_someone_else_on_the_team_is_refused(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        self.signed_in = self.tola
        response = await self.post(payment_id)
        self.assertEqual((response.status_code, response.json()["detail"]),
                         (403, "Only the person who started this top-up can cancel it"))
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_an_unknown_top_up_is_not_found(self):
        response = await self.post(uuid4())
        self.assertEqual((response.status_code, response.json()["detail"]), (404, "Top-up not found"))


class CancelByLinkTests(TopUpTestCase):
    """The cancel page, with the key its link carries (owner, 2026-12-12). ToroForge brings the payer
    back in a new tab, and that tab may not be logged in (an old tab still holding the login, a
    browser that blocks the API's cookies): before, the page then cancelled nothing and still said
    "Payment cancelled", and the wallet showed the top-up pending for the rest of the hour."""

    async def test_with_its_key_it_is_cancelled_as_its_payer_would(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        payments = self.toroforge(answer=looked_up(unpaid()))
        self.assertEqual(await top_ups.cancel_by_link(self.db, payment_id, cancel_key(payment_id), payments),
                         "cancelled")
        payment = await self.payment(payment_id)
        self.assertEqual((payment.status, payment.failure_reason), (PaymentTransactionStatus.CANCELED, top_ups.CANCELLED))
        self.assertEqual(await self.balance(self.treasury), 20000)  # no money moved
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_cancelled"))).all()
        self.assertEqual(row.actor_name, "bisi")  # the link was on their checkout page only

    async def test_the_same_rules_hold_a_paid_one_is_added_not_cancelled(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        self.assertEqual(await top_ups.cancel_by_link(self.db, payment_id, cancel_key(payment_id), self.toroforge()),
                         "added")
        self.assertEqual(await self.balance(self.treasury), 70000)

    async def test_any_other_key_cancels_nothing_and_asks_nobody(self):
        """A wrong key and an unknown top-up get the same answer, so guessing learns nothing."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        payments = self.toroforge(answer=looked_up(unpaid()))
        right = cancel_key(payment_id)
        for key in ("", "not-the-key", right[:-1], right.upper(), right + "0", cancel_key(uuid4()), "é" * 32):
            with self.subTest(key=key), self.assertRaisesRegex(NotFound, "^Top-up not found$"):
                await top_ups.cancel_by_link(self.db, payment_id, key, payments)
        unknown = uuid4()
        with self.assertRaisesRegex(NotFound, "^Top-up not found$"):
            await top_ups.cancel_by_link(self.db, unknown, cancel_key(unknown), payments)
        payments.get_payment_by_txid.assert_not_awaited()
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)


class CancelByLinkRouteTests(RouteTestCase):
    """POST /toroforge/funding/{payment}/cancel-by-link, as the cancel page calls it with its link's
    key: nobody is logged in here, and no login is asked for."""

    async def post(self, payment_id, body):
        from httpx import Request
        response = await self.app.handle_async_request(
            Request("POST", f"http://test/toroforge/funding/{payment_id}/cancel-by-link", json=body))
        await response.aread()
        return response

    async def test_the_link_cancels_it_without_a_login(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        response = await self.post(payment_id, {"key": cancel_key(payment_id)})
        self.assertEqual((response.status_code, response.json()),
                         (200, {"payment_transaction_id": str(payment_id), "outcome": "cancelled",
                                "message": "Top-up cancelled; no money was taken"}))

    async def test_a_wrong_key_is_not_found(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        response = await self.post(payment_id, {"key": cancel_key(uuid4())})
        self.assertEqual((response.status_code, response.json()["detail"]), (404, "Top-up not found"))
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_no_key_is_refused(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        for body in ({}, {"key": ""}, {"key": "k" * 200}):
            with self.subTest(body=str(body)[:20]):
                self.assertEqual((await self.post(payment_id, body)).status_code, 422)
        self.payments.get_payment_by_txid.assert_not_awaited()


class WorkerTests(TopUpTestCase):
    async def test_the_sweep_settles_top_ups_with_the_other_stuck_actions(self):
        from app.infrastructure.workers import stuck_actions
        payment_id = await self.start(self.treasury, self.bisi)
        payments = self.toroforge()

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
