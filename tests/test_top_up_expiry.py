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
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select, update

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

    def watched(self, payments) -> list:
        """The same answers, noting each time ToroForge or Toronet is asked whether a database
        transaction was open (a connection held for as long as they take to answer)."""
        held = []
        for name in ("get_payment_by_txid", "get_address_history"):
            def ask(*args, _asked=getattr(payments, name), _name=name, **kwargs):
                held.append((_name, self.db.in_transaction()))
                return _asked(*args, **kwargs)
            setattr(payments, name, ask)
        return held

    async def logged(self, action):
        return (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == action))).all()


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
        self.assertIsNotNone((await self.payment(stuck)).checked_at)

    async def test_a_late_look_takes_its_turn_among_the_pending(self):
        # Review, 2026-12-16: the late ones came after every pending one, so with many pending they
        # could wait their whole week unasked.
        late = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.settle(self.toroforge(answer=looked_up(unpaid())))  # expired: watched for a late payment
        (await self.payment(late)).external_payment_id = "TX0"  # the fake gives each start TX1
        await self.db.commit()
        pending = await self.start(self.treasury, self.bisi, hours_ago=0.5)
        now = datetime.now(timezone.utc)
        payment = await self.payment(pending)
        payment.checked_at = now + timedelta(hours=1)
        await self.db.commit()  # asked at every run since
        self.assertEqual(await top_ups.due(self.db, now=now + timedelta(hours=2)), [late, pending])

    async def test_the_database_picks_each_run_s_batch_in_turn(self):
        # Review, 2026-12-16: every candidate was read into memory, then filtered and ordered.
        older = await self.start(self.treasury, self.bisi, hours_ago=0.5)
        (await self.payment(older)).external_payment_id = "TX0"  # the fake gives each start TX1
        await self.db.commit()
        newer = await self.start(self.treasury, self.bisi, hours_ago=0.4)
        self.assertEqual(await top_ups.due(self.db, limit=1), [older])  # never asked: the oldest first
        (await self.payment(older)).checked_at = datetime.now(timezone.utc)
        await self.db.commit()
        self.assertEqual(await top_ups.due(self.db, limit=1), [newer])
        self.assertTrue(await top_ups.any_due(self.db))
        (await self.payment(newer)).external_payment_id = "TX2"
        await self.db.commit()
        fresh = await self.start(self.treasury, self.bisi, hours_ago=0.05)  # on its checkout page, maybe
        self.assertNotIn(fresh, await top_ups.due(self.db))

    async def test_out_of_time_the_rest_wait_for_the_next_run(self):
        # Review, 2026-12-16: the wallets' job is bounded, so the clinics' worker is never held long.
        payment_id = await self.start(self.treasury, self.bisi)
        payments = self.toroforge()
        self.assertEqual(await self.settle(payments, until=time.monotonic() - 1), {top_ups.NOT_REACHED: 1})
        payments.get_payment_by_txid.assert_not_awaited()  # not asked
        payment = await self.payment(payment_id)
        self.assertEqual(payment.status, PaymentTransactionStatus.PENDING)
        self.assertIsNone(payment.checked_at)  # so still the first asked next time
        self.assertEqual(await top_ups.due(self.db), [payment_id])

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

    async def test_a_late_look_toroforge_did_not_answer_waits_its_hour_too(self):
        # Noted before it is asked: one ToroForge cannot answer about never stays first in line.
        payment_id = await self.expired(self.treasury, self.bisi)
        now = datetime.now(timezone.utc)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            self.assertEqual(await self.settle(self.toroforge(error=RuntimeError("down")), now=now + timedelta(hours=2)),
                             {top_ups.ERROR: 1})
        self.assertEqual(await top_ups.due(self.db, now=now + timedelta(hours=2, minutes=10)), [])
        self.assertEqual(await top_ups.due(self.db, now=now + timedelta(hours=3, minutes=5)), [payment_id])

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

    async def test_a_paid_one_whose_money_is_not_on_toronet_is_noted_as_paid(self):
        """ToroForge called it paid: from here it is never closed as unpaid (PaidForGoodTests)."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        self.assertEqual(await self.cancel(payment_id, self.toroforge(history=[])), "pending")
        self.assertTrue((await self.payment(payment_id)).details[top_ups.PAID_SEEN])
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            self.assertEqual(await self.cancel(payment_id, self.toroforge(answer=looked_up(unpaid()))), "pending")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.logged("funding_cancelled"), [])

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


class CancelUnconfirmedTests(TopUpTestCase):
    """The payer pressed cancel while ToroForge could not be asked (review, 2026-12-17). Before, the
    top-up was cancelled at once and the page said "no money was taken", on nobody's word: a payer
    who had paid in another tab, during ToroForge's outage, was told so too, and could pay again.
    Now it stays pending with the cancel noted, and the worker settles it on ToroForge's answer."""

    NO_ANSWER = ({"error": TimeoutError("down")}, {"error": ToroForgeHTTPError("502")},
                 {"answer": {"result": False, "message": "No transaction found"}}, {"answer": {"result": False}},
                 {"answer": {"data": None}})

    async def cancel(self, payment_id, payments):
        return await top_ups.cancel(self.db, payment_id, payments, wallet_id=self.treasury.id, by=self.bisi)

    async def unconfirmed(self, *, hours_ago=0.05):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=hours_ago)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            self.assertEqual(await self.cancel(payment_id, self.toroforge(error=TimeoutError("down"))), "unconfirmed")
        return payment_id

    async def test_without_toroforges_answer_nothing_is_cancelled_and_nothing_says_no_money_was_taken(self):
        for no_answer in self.NO_ANSWER:
            with self.subTest(no_answer=str(no_answer)[:40]):
                payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
                with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
                    outcome = await self.cancel(payment_id, self.toroforge(**no_answer))
                self.assertEqual(outcome, "unconfirmed")
                payment, ledger = await self.payment(payment_id), await self.ledger(payment_id)
                self.assertEqual((payment.status, payment.failure_reason, ledger.status),
                                 (PaymentTransactionStatus.PENDING, None, LedgerStatus.PENDING))
                self.assertTrue(payment.details[top_ups.CANCEL_ASKED])
                # Each start here gets ToroForge's id TX1, and an id is one payment's only.
                payment.external_payment_id = f"TX-{uuid4()}"
                await self.db.commit()
        self.assertEqual(await self.logged("funding_cancelled"), [])
        self.assertEqual(await self.notified(), [])

    async def test_the_worker_cancels_it_as_soon_as_toroforge_says_nobody_paid(self):
        """Three minutes old: not waited for the hour, nor for the first check's ten minutes. The
        page could only say it was still being checked, so the bell tells them how it ended."""
        payment_id = await self.unconfirmed()
        self.assertEqual(await top_ups.due(self.db), [payment_id])
        self.assertEqual(await self.settle(self.toroforge(answer=looked_up(unpaid()))), {"cancelled": 1})

        payment, ledger = await self.payment(payment_id), await self.ledger(payment_id)
        self.assertEqual((payment.status, payment.failure_reason), (PaymentTransactionStatus.CANCELED, top_ups.CANCELLED))
        self.assertEqual(to_ledger_row(entry=ledger, wallet=self.treasury).status, "cancelled")
        self.assertEqual(await self.balance(self.treasury), 20000)
        [row] = await self.logged("funding_cancelled")
        self.assertEqual((row.summary, row.actor_name),
                         ("Cancelled adding 500.00 USD to the DSO's wallet on ToroForge's checkout page. "
                          "No money was taken.", "bisi"))
        self.assertEqual(await self.notices(self.bisi), [(
            "top_up_expired",
            "No money was taken: your top-up of $500.00 to the DSO's wallet is cancelled, now that ToroForge has "
            "confirmed no payment was made. You can start a new one.", self.dso.id, None, None)])
        self.assertEqual(await self.notified(), ["bisi"])
        self.dropped.assert_awaited()

    async def test_toroforge_finding_nothing_cancels_it_too(self):
        payment_id = await self.unconfirmed()
        self.assertEqual(await self.settle(self.toroforge(answer=NOT_FOUND)), {"cancelled": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.CANCELED)

    async def test_paid_after_all_it_is_added_never_cancelled(self):
        """The outage the cancel met hid a payment made in another tab."""
        payment_id = await self.unconfirmed()
        self.assertEqual(await self.settle(self.toroforge()), {"added": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        self.assertEqual(await self.logged("funding_cancelled"), [])

    async def test_while_toroforge_still_cannot_answer_it_stays_pending_however_long(self):
        payment_id = await self.unconfirmed(hours_ago=5)
        for no_answer in self.NO_ANSWER:
            with self.subTest(no_answer=str(no_answer)[:40]):
                with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
                    self.assertEqual(await self.settle(self.toroforge(**no_answer)), {"error": 1})
                self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.notified(), [])

    async def test_pressing_cancel_again_once_toroforge_answers_cancels_it_on_the_page(self):
        payment_id = await self.unconfirmed()
        asked_at = (await self.payment(payment_id)).details[top_ups.CANCEL_ASKED]
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            await self.cancel(payment_id, self.toroforge(error=TimeoutError("down")))
        self.assertEqual((await self.payment(payment_id)).details[top_ups.CANCEL_ASKED], asked_at)  # the first time stays
        self.assertEqual(await self.cancel(payment_id, self.toroforge(answer=looked_up(unpaid()))), "cancelled")
        self.assertEqual(await self.notified(), [])  # they are on the page
        self.assertEqual(len(await self.logged("funding_cancelled")), 1)

    async def test_cancelled_by_the_worker_it_is_still_watched_for_a_late_payment(self):
        payment_id = await self.unconfirmed()
        await self.settle(self.toroforge(answer=looked_up(unpaid())))
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual(await self.settle(self.toroforge(), now=later), {"arrived late": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)

    async def test_the_link_without_a_login_is_held_to_the_same_rule(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            outcome = await top_ups.cancel_by_link(self.db, payment_id, cancel_key(payment_id),
                                                   self.toroforge(error=TimeoutError("down")))
        self.assertEqual(outcome, "unconfirmed")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)


class ShownPaidAfterClosingTests(TopUpTestCase):
    """A top-up closed unpaid whose ToroForge record later shows a payment that cannot be added yet
    (review, 2026-12-17). It was asked about hourly for a week and then never again: one ToroForge
    called paid on the sixth day, its money not on Toronet yet, was dropped on the seventh, and
    stayed "no money was taken" for good with the card charged. Now it is opened again at once:
    pending, as its record says, and asked about for as long as it takes."""

    async def expired(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.settle(self.toroforge(answer=looked_up(unpaid())))
        await self.db.execute(UserNotification.__table__.delete())
        await self.db.commit()
        self.dropped.reset_mock()
        return payment_id

    async def test_paid_on_the_sixth_day_its_money_on_toronet_on_the_eighth_it_is_added(self):
        payment_id = await self.expired()
        start = datetime.now(timezone.utc)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            self.assertEqual(await self.settle(self.toroforge(history=[]), now=start + timedelta(days=6)),
                             {"reopened": 1})

        payment, ledger = await self.payment(payment_id), await self.ledger(payment_id)
        self.assertEqual((payment.status, payment.failure_reason, payment.failed_at),
                         (PaymentTransactionStatus.PENDING, None, None))
        self.assertEqual((ledger.status, ledger.failure_reason), (LedgerStatus.PENDING, None))
        self.assertEqual(to_ledger_row(entry=ledger, wallet=self.treasury).status, "pending")  # no longer "expired"
        self.assertTrue(payment.details[top_ups.PAID_SEEN])
        self.assertEqual(await self.balance(self.treasury), 20000)  # nothing added on ToroForge's word alone
        [row] = await self.logged("funding_reopened")
        self.assertEqual(row.summary, "ToroForge shows a payment for the 500.00 USD top-up to the DSO's wallet that "
                                      "expired; it is pending again, and is added once its money reaches FumiSync")
        self.dropped.assert_awaited()  # the wallet pages show it pending at once

        # Past its week of late looks, it is still asked about, on every run.
        eighth_day = start + timedelta(days=8)
        self.assertEqual(await top_ups.due(self.db, now=eighth_day), [payment_id])
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):  # our team is told
            self.assertEqual(await self.settle(self.toroforge(history=[]), now=eighth_day), {"needs a person": 1})
        self.assertEqual(await self.settle(self.toroforge(), now=eighth_day + timedelta(minutes=5)), {"added": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual((await self.ledger(payment_id)).status, LedgerStatus.POSTED)
        self.assertEqual(await self.balance(self.treasury), 70000)
        self.assertEqual([to for to, _, _ in await self.emails()], ["bisi@clinic.example"])  # the receipt

    async def test_however_long_it_takes_it_is_never_dropped(self):
        payment_id = await self.expired()
        start = datetime.now(timezone.utc)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            await self.settle(self.toroforge(history=[]), now=start + timedelta(days=6))
        for days in (7, 8, 30, 400):
            with self.subTest(days=days):
                self.assertEqual(await top_ups.due(self.db, now=start + timedelta(days=days)), [payment_id])

    async def test_toronet_not_answering_opens_it_again_too(self):
        """ToroForge's word that the card was charged is enough to stop calling it unpaid."""
        payment_id = await self.expired()
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            counts = await self.settle(self.toroforge(history_error=ToroForgeTimeoutError("down")), now=later)
        self.assertEqual(counts, {"reopened": 1})
        payment = await self.payment(payment_id)
        self.assertEqual(payment.status, PaymentTransactionStatus.PENDING)
        self.assertTrue(payment.details[top_ups.PAID_SEEN])

    async def test_paid_but_not_minted_yet_opens_it_again_too(self):
        """Its record no longer says nobody paid. Not noted as paid: no chain transaction yet."""
        payment_id = await self.expired()
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            counts = await self.settle(self.toroforge(answer=looked_up(record(**NOT_MINTED))), now=later)
        self.assertEqual(counts, {"reopened": 1})
        payment = await self.payment(payment_id)
        self.assertEqual(payment.status, PaymentTransactionStatus.PENDING)
        self.assertNotIn(top_ups.PAID_SEEN, payment.details)
        self.assertEqual(await self.settle(self.toroforge(), now=later + timedelta(minutes=5)), {"added": 1})

    async def test_money_the_wallet_cannot_take_yet_opens_it_again_too(self):
        payment_id = await self.expired()
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch("app.services.billing.funding_service.MAX_MINOR", 100), \
                self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            self.assertEqual(await self.settle(self.toroforge(), now=later), {"reopened": 1})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.balance(self.treasury), 20000)
        self.assertEqual(await self.settle(self.toroforge(), now=later + timedelta(minutes=5)), {"added": 1})
        self.assertEqual(await self.balance(self.treasury), 70000)

    async def test_one_the_payer_cancelled_is_opened_again_the_same_way(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        await top_ups.cancel(self.db, payment_id, self.toroforge(answer=looked_up(unpaid())),
                             wallet_id=self.treasury.id, by=self.bisi)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            self.assertEqual(await self.settle(self.toroforge(history=[]), now=later), {"reopened": 1})
        [row] = await self.logged("funding_reopened")
        self.assertIn("that was cancelled; it is pending again", row.summary)

    async def test_paid_and_on_toronet_at_once_it_is_added_in_one_step_as_before(self):
        payment_id = await self.expired()
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual(await self.settle(self.toroforge(), now=later), {"arrived late": 1})
        self.assertEqual(await self.logged("funding_reopened"), [])
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)

    async def test_one_nobody_ever_paid_is_still_dropped_after_its_week(self):
        payment_id = await self.expired()
        start = datetime.now(timezone.utc)
        payments = self.toroforge(answer=looked_up(unpaid()))
        self.assertEqual(await self.settle(payments, now=start + timedelta(days=6)), {"still expired": 1})
        self.assertEqual(await top_ups.due(self.db, now=start + timedelta(days=8)), [])
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.CANCELED)


class PaidForGoodTests(TopUpTestCase):
    """Once ToroForge's record has named a top-up's chain transaction (the card was charged), the
    top-up is never again closed as unpaid, whatever ToroForge answers later: an API answering
    wrongly during trouble would otherwise turn a charged card into "no money was taken"."""

    async def seen_paid(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=3)
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            await self.settle(self.toroforge(history=[]))  # paid; its money not on Toronet
        self.assertTrue((await self.payment(payment_id)).details[top_ups.PAID_SEEN])
        return payment_id

    async def test_toroforge_showing_no_payment_later_never_expires_it(self):
        payment_id = await self.seen_paid()
        for answer in (NOT_FOUND, looked_up(unpaid())):
            with self.subTest(answer=str(answer)[:40]):
                with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
                    self.assertEqual(await self.settle(self.toroforge(answer=answer)), {"needs a person": 1})
                self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.notified(), [])  # nobody is told "no money was taken"

    async def test_its_payer_cannot_cancel_it_as_unpaid_either(self):
        payment_id = await self.seen_paid()
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            outcome = await top_ups.cancel(self.db, payment_id, self.toroforge(answer=looked_up(unpaid())),
                                           wallet_id=self.treasury.id, by=self.bisi)
        self.assertEqual(outcome, "pending")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_when_it_was_first_seen_paid_stays(self):
        payment_id = await self.seen_paid()
        first = (await self.payment(payment_id)).details[top_ups.PAID_SEEN]
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            await self.settle(self.toroforge(history=[]), now=datetime.now(timezone.utc) + timedelta(hours=1))
        self.assertEqual((await self.payment(payment_id)).details[top_ups.PAID_SEEN], first)

    async def test_its_money_arriving_adds_it_as_any_other(self):
        payment_id = await self.seen_paid()
        self.assertEqual(await self.settle(self.toroforge()), {"added": 1})
        self.assertEqual(await self.balance(self.treasury), 70000)


class NothingHeldTests(TopUpTestCase):
    """No database transaction is open while ToroForge or Toronet is asked (review, 2026-12-17): a
    slow or hanging provider held one of the pool's connections for as long as it took, on the
    worker's checks, the payer's cancel and the payer's own check alike."""

    async def as_the_worker_starts(self):
        """The worker's own session has read nothing yet: the wallet is read from the database."""
        await self.db.commit()
        self.db.expunge_all()

    async def test_the_workers_check_of_a_pending_one(self):
        payment_id = await self.start(self.treasury, self.bisi)
        payments = self.toroforge()
        held = self.watched(payments)
        await self.as_the_worker_starts()
        self.assertEqual(await self.settle(payments), {"added": 1})
        self.assertEqual(held, [("get_payment_by_txid", False), ("get_address_history", False)])
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)

    async def test_the_workers_check_of_one_closed_unpaid(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.settle(self.toroforge(answer=looked_up(unpaid())))
        payments = self.toroforge()
        held = self.watched(payments)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        await self.as_the_worker_starts()
        self.assertEqual(await self.settle(payments, now=later), {"arrived late": 1})
        self.assertEqual(held, [("get_payment_by_txid", False), ("get_address_history", False)])
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)

    async def test_the_workers_check_that_opens_one_again(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.settle(self.toroforge(answer=looked_up(unpaid())))
        payments = self.toroforge(history=[])
        held = self.watched(payments)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        await self.as_the_worker_starts()
        with self.assertLogs("app.services.billing.top_up_confirmation", "WARNING"):
            self.assertEqual(await self.settle(payments, now=later), {"reopened": 1})
        self.assertEqual(held, [("get_payment_by_txid", False), ("get_address_history", False)])
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

    async def test_each_of_a_runs_checks(self):
        for txid in ("TX-A", "TX-B", "TX-C"):
            payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.5)
            (await self.payment(payment_id)).external_payment_id = txid
            await self.db.commit()
        payments = self.toroforge(answer=NOT_FOUND)
        held = self.watched(payments)
        await self.as_the_worker_starts()
        self.assertEqual(await self.settle(payments), {"waiting": 3})
        self.assertEqual(held, [("get_payment_by_txid", False)] * 3)

    async def test_the_payers_cancel(self):
        for answer, outcome in ((looked_up(unpaid()), "cancelled"), (None, "added")):
            with self.subTest(outcome=outcome):
                payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
                payments = self.toroforge(answer=answer)
                held = self.watched(payments)
                self.assertEqual(await top_ups.cancel(self.db, payment_id, payments, wallet_id=self.treasury.id,
                                                      by=self.bisi), outcome)
                self.assertTrue(held)
                self.assertEqual({open_ for _, open_ in held}, {False})
                (await self.payment(payment_id)).external_payment_id = f"TX-{uuid4()}"
                await self.db.commit()

    async def test_the_cancel_link(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        payments = self.toroforge(answer=looked_up(unpaid()))
        held = self.watched(payments)
        await top_ups.cancel_by_link(self.db, payment_id, cancel_key(payment_id), payments)
        self.assertEqual(held, [("get_payment_by_txid", False)])

    async def test_the_payers_own_check(self):
        payment_id = await self.start(self.treasury, self.bisi)
        service = self.service(self.treasury)
        held = self.watched(service.payment_client)
        await service.verify_wallet_deposit(wallet_id=self.treasury.id, payment_transaction_id=payment_id,
                                            txid="TX1", checked_by=person(self.bisi))
        self.assertEqual(held, [("get_payment_by_txid", False), ("get_address_history", False)])
        self.assertEqual(await self.balance(self.treasury), 70000)

    async def test_what_is_done_with_the_answer_checks_the_top_up_again(self):
        """Nothing is held, so the top-up may be settled while ToroForge is asked: the payer's own
        check adds it during the worker's look, which then changes nothing."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        payments = self.toroforge(answer=looked_up(unpaid()))  # stale by the time it comes back

        async def added_meanwhile(**_):
            await self.service(self.treasury).verify_wallet_deposit(
                wallet_id=self.treasury.id, payment_transaction_id=payment_id, txid="TX1", checked_by=person(self.bisi))
            return looked_up(unpaid())
        payments.get_payment_by_txid = added_meanwhile
        self.assertEqual(await self.settle(payments), {})  # settled: nothing to count
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual(await self.balance(self.treasury), 70000)  # added once, and never expired


class SeenPaidMeanwhileTests(TopUpTestCase):
    """Nothing is held while ToroForge is asked, so another process may note the top-up as paid
    before a slow "nobody paid" answer comes back (ToroForge answering one of them wrongly). The
    close looks again under the top-up's lock, and leaves it."""

    def slow_unpaid_answer(self, payment_id):
        payments = self.toroforge()
        asked = []

        async def answer(**_):
            if not asked:  # another process's look, saved while this one waits for its answer
                current = (await self.db.execute(select(PaymentTransaction.details).where(
                    PaymentTransaction.id == payment_id))).scalar_one()
                await self.db.execute(update(PaymentTransaction).where(PaymentTransaction.id == payment_id).values(
                    details={**current, top_ups.PAID_SEEN: datetime.now(timezone.utc).isoformat()})
                    .execution_options(synchronize_session=False))
                await self.db.commit()
            asked.append(1)
            return looked_up(unpaid())
        payments.get_payment_by_txid = answer
        return payments

    async def test_the_workers_look_does_not_expire_it(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        self.assertEqual(await self.settle(self.slow_unpaid_answer(payment_id)), {})
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.notified(), [])

    async def test_the_payers_cancel_does_not_cancel_it(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        with self.assertLogs("app.services.billing.top_up_confirmation", "ERROR"):
            outcome = await top_ups.cancel(self.db, payment_id, self.slow_unpaid_answer(payment_id),
                                           wallet_id=self.treasury.id, by=self.bisi)
        self.assertEqual(outcome, "pending")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.logged("funding_cancelled"), [])


class TwoRunsAtOnceTests(TopUpTestCase):
    """The wallets' job on two worker processes at a time (one still working as the next sweep rings
    another): both pick the same top-ups. The second waited for the first one's row lock, then asked
    ToroForge about the top-up too (review, 2026-12-17): two questions for one answer. A run now
    carries when each top-up was last asked as it picked it, and leaves one asked about since."""

    async def both_pick(self, now=None):
        """Two runs' picks, made before either asked: the same top-ups, each last asked when it was."""
        picked = await top_ups._picked(self.db, now=now)
        self.assertEqual(len(picked), 1)
        return patch.object(top_ups, "_picked", AsyncMock(return_value=picked))

    async def test_a_top_up_two_runs_picked_is_asked_about_once(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.5)
        payments = self.toroforge(answer=looked_up(unpaid()))
        with await self.both_pick():
            first, second = await self.settle(payments), await self.settle(payments)
        self.assertEqual((first, second), ({"waiting": 1}, {top_ups.ASKED_MEANWHILE: 1}))
        payments.get_payment_by_txid.assert_awaited_once()  # was twice
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)
        self.assertEqual(await self.settle(payments), {"waiting": 1})  # the next run picks it, and asks
        self.assertEqual(payments.get_payment_by_txid.await_count, 2)

    async def test_one_asked_about_at_an_earlier_run_is_asked_once_more_not_twice(self):
        await self.start(self.treasury, self.bisi, hours_ago=0.5)
        payments = self.toroforge(answer=looked_up(unpaid()))
        self.assertEqual(await self.settle(payments), {"waiting": 1})  # an earlier run: asked, and noted
        with await self.both_pick():
            first, second = await self.settle(payments), await self.settle(payments)
        # The first of the two is not taken for the late one: it was last asked when it was picked.
        self.assertEqual((first, second), ({"waiting": 1}, {top_ups.ASKED_MEANWHILE: 1}))
        self.assertEqual(payments.get_payment_by_txid.await_count, 2)

    async def test_the_paid_one_is_added_by_the_first_and_left_by_the_second(self):
        payment_id = await self.start(self.treasury, self.bisi)
        payments, before = self.toroforge(), await self.balance(self.treasury)
        with await self.both_pick():
            first, second = await self.settle(payments), await self.settle(payments)
        self.assertEqual((first, second), ({"added": 1}, {}))  # settled meanwhile: nothing to count
        payments.get_payment_by_txid.assert_awaited_once()
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.SUCCEEDED)
        self.assertEqual(await self.balance(self.treasury), before + 50000)  # once

    async def test_a_late_look_two_runs_picked_is_made_once(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=1.5)
        await self.settle(self.toroforge(answer=looked_up(unpaid())))  # expired: watched for a late payment
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        payments = self.toroforge(answer=looked_up(unpaid()))
        with await self.both_pick(now=later):
            first = await self.settle(payments, now=later)
            second = await self.settle(payments, now=later + timedelta(seconds=5))
        self.assertEqual((first, second), ({"still expired": 1}, {top_ups.ASKED_MEANWHILE: 1}))
        payments.get_payment_by_txid.assert_awaited_once()
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.CANCELED)

    async def test_a_check_made_on_its_own_always_asks(self):
        # Not from a run's pick (a test, a tool): nothing to compare, as before.
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.5)
        payments = self.toroforge(answer=looked_up(unpaid()))
        for _ in range(2):
            self.assertEqual(await top_ups.check(self.db, payment_id, payments), top_ups.WAITING)
        self.assertEqual(payments.get_payment_by_txid.await_count, 2)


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
        limiter = patch("app.infrastructure.middleware.ops_redis", SimpleNamespace(eval=AsyncMock(return_value=1)))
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

    async def test_toroforge_down_the_page_is_told_it_is_not_cancelled_yet(self):
        """Never "cancelled; no money was taken" without ToroForge's answer (review, 2026-12-17).
        "pending" is the outcome the page already shows as "Not cancelled yet"."""
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        self.payments.get_payment_by_txid.side_effect = ToroForgeTimeoutError("down")
        response = await self.post(payment_id)
        body = response.json()
        self.assertEqual((response.status_code, body["outcome"]), (200, "pending"))
        self.assertNotIn("no money was taken", body["message"].lower())
        self.assertEqual(body["message"],
                         "Your checkout is closed, but ToroForge could not be reached to confirm that no payment was "
                         "made, so the top-up is not cancelled yet. FumiSync keeps asking: it is cancelled as soon as "
                         "ToroForge confirms nothing was paid, and added if something was. Please wait for that "
                         "before trying again.")
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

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

    async def test_toroforge_down_the_link_is_told_it_is_not_cancelled_yet(self):
        payment_id = await self.start(self.treasury, self.bisi, hours_ago=0.05)
        self.payments.get_payment_by_txid.side_effect = ToroForgeTimeoutError("down")
        response = await self.post(payment_id, {"key": cancel_key(payment_id)})
        self.assertEqual((response.status_code, response.json()["outcome"]), (200, "pending"))
        self.assertIn("is not cancelled yet", response.json()["message"])
        self.assertEqual((await self.payment(payment_id)).status, PaymentTransactionStatus.PENDING)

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
    async def test_the_wallet_checks_job_settles_top_ups(self):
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
            result = await stuck_actions.settle_wallet_checks()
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
