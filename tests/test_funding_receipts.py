"""A top-up's receipt (owner, 2026-12-10).

Whoever started the top-up gets the receipt by email, with a PDF of it attached: the total they
paid (the top-up, FumiSync's fee, and ToroForge's processing fee from its payment record), the
payment's own id as the receipt number, no company registration number. Nobody else gets the
email: the rest of the people who can see the wallet get a notice in the bell. A failed top-up
sends nothing.
"""
import email
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select

from app.emails import messages, receipt_pdf
from app.infrastructure import line_queue
from app.infrastructure.email import build_message
from app.models.entities import (OutboundEmail, PaymentTransaction, PaymentTransactionStatus, RoleType,
                                 UserNotification, Wallet, WalletStatus, WalletType)
from app.security.encryption import decode_json_secret
from app.services.audit_logs import person
from app.services.billing import funding_receipts
from app.services.billing.funding_service import ToroForgeFundingService
from test_clinic_team import ClinicTeamTestCase, setUpModule, tearDownModule  # noqa: F401 (the module's guard)

RECEIPT = dict(name="Ọlọ́ṣẹ Adébáyọ̀", email="seun@clinic.example", receipt_number="3f2a9c1e-7b4d-4c2a-9e1f-5a6b7c8d9e0f",
               paid_on="10 December 2026", paid_at="10 Dec 2026, 14:03 WAT", method="Card", wallet="Lagoon",
               wallet_kind="Clinic wallet", amount="$500.00", fee="$1.50", processing_fee="$13.93", total="$515.43",
               balance_after="$1,250.00", reference="TX1", link="https://www.fumisync.com")


class FeeAndMoneyTests(unittest.TestCase):
    def test_toroforges_fee_is_read_from_its_payment_record(self):
        for value, cents in (("13.93", 1393), (13.93, 1393), ("0", 0), (0, 0), ("0.435", 44), ("1,000", None),
                             ("", None), ("  ", None), (None, None), ("-1", None), ("abc", None), ("NaN", None)):
            with self.subTest(value=value):
                self.assertEqual(funding_receipts.reported_fee_minor({"TX_Fee": value}, "USD"), cents)
        self.assertIsNone(funding_receipts.reported_fee_minor({}, "USD"))
        self.assertIsNone(funding_receipts.reported_fee_minor(None, "USD"))

    def test_money_always_shows_its_cents(self):
        self.assertEqual(funding_receipts.shown(50000, "USD"), "$500.00")
        self.assertEqual(funding_receipts.shown(125000050, "USD"), "$1,250,000.50")
        self.assertEqual(funding_receipts.shown(0, "USD"), "$0.00")
        self.assertEqual(funding_receipts.shown(125000, "NGN"), "1,250.00 NGN")

    def test_the_total_adds_toroforges_fee_only_when_it_reported_one(self):
        payment = PaymentTransaction(amount_minor=50000, fee_minor=150, provider_fee_minor=1393)
        self.assertEqual(funding_receipts.total_paid_minor(payment), 51543)
        payment.provider_fee_minor = None
        self.assertEqual(funding_receipts.total_paid_minor(payment), 50150)


class ReceiptEmailTests(unittest.TestCase):
    def test_the_email_shows_the_total_and_carries_the_pdf(self):
        message = messages.render("funding_receipt", RECEIPT)
        self.assertEqual(message.subject, "Your FumiSync receipt: $500.00 added to Lagoon")
        for words in ("Hi Ọlọ́ṣẹ Adébáyọ̀, your top-up went through: $500.00 is now in Lagoon's wallet.",
                      "Total paid: $515.43", "Receipt number: 3f2a9c1e-7b4d-4c2a-9e1f-5a6b7c8d9e0f",
                      "FumiSync fee: $1.50", "Processing fee: $13.93 (Charged by ToroForge, our payment provider)",
                      "Wallet balance after this top-up: $1,250.00", "ToroForge reference: TX1",
                      "Your receipt is attached as a PDF"):
            self.assertIn(words, message.text)
        self.assertIn("$515.43", message.html)
        self.assertNotIn("registration", message.text.lower())  # no company number, as the owner asked
        [pdf] = message.attachments
        self.assertEqual((pdf.filename, pdf.content_type), ("FumiSync-receipt-3f2a9c1e.pdf", "application/pdf"))
        self.assertTrue(pdf.data.startswith(b"%PDF-"))

    def test_without_toroforges_fee_the_total_says_it_leaves_it_out(self):
        message = messages.render("funding_receipt", {**RECEIPT, "processing_fee": None, "total": "$501.50"})
        self.assertIn("Total, without the processing fee: $501.50", message.text)
        self.assertIn("Processing fee: Not reported (ToroForge, our payment provider, did not report its fee", message.text)
        self.assertNotIn("Total paid", message.text)

    def test_the_email_still_goes_when_its_pdf_cannot_be_made(self):
        with patch.object(receipt_pdf, "build", side_effect=RuntimeError("no fonts")), \
                self.assertLogs("app.emails.messages", "ERROR"):
            message = messages.render("funding_receipt", RECEIPT)
        self.assertEqual(message.attachments, ())
        self.assertIn("Total paid: $515.43", message.text)
        self.assertNotIn("attached", message.text)

    def test_the_pdf_goes_with_the_text_and_the_html(self):
        message = messages.render("funding_receipt", RECEIPT)
        sent = email.message_from_bytes(bytes(build_message(to="seun@clinic.example", subject=message.subject,
                                                            body=message.text, html=message.html,
                                                            attachments=message.attachments)))
        self.assertEqual(sent.get_content_type(), "multipart/mixed")
        body, attached = sent.get_payload()
        self.assertEqual([part.get_content_type() for part in body.get_payload()], ["text/plain", "text/html"])
        self.assertEqual((attached.get_content_type(), attached.get_filename()),
                         ("application/pdf", "FumiSync-receipt-3f2a9c1e.pdf"))
        self.assertEqual(attached.get_payload(decode=True), message.attachments[0].data)

    def test_any_name_prints(self):
        """A character the font lacks (an emoji, Chinese) is left out; the receipt is still made."""
        # Invisible characters go too: a zero-width space the font has, a NUL it has not.
        self.assertEqual(receipt_pdf.printable("Ọlọ́ṣẹ  😀\tAdé\u200bbáyọ̀\x00"), "Ọlọ́ṣẹ Adébáyọ̀")
        pdf = receipt_pdf.build({**RECEIPT, "name": "王 😀", "wallet": "x" * 300, "reference": None,
                                 "support": messages.SUPPORT, "address": messages.ADDRESS})
        self.assertTrue(pdf.startswith(b"%PDF-"))


class FundingReceiptTestCase(ClinicTeamTestCase):
    """Bright Smiles (Tola owns it; Bisi is a manager, Dayo staff) has its own wallet, the DSO's.
    Lagoon, Femi's stand-alone clinic, has its own too; Ada manages it with Femi, Bayo is its staff."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bisi = await self.user("bisi")
        await self.dso_role(self.bisi, RoleType.MANAGER)
        self.dayo = await self.user("dayo")
        await self.dso_role(self.dayo, RoleType.STAFF)
        self.ada = await self.user("ada")
        await self.role(self.ada, self.lagoon, RoleType.MANAGER)
        self.bayo = await self.user("bayo")
        await self.role(self.bayo, self.lagoon, RoleType.STAFF)
        self.lagoon.clinic_timezone = "Africa/Lagos"
        self.treasury = Wallet(id=uuid4(), dso_id=self.dso.id, wallet_type=WalletType.DSO_TREASURY,
                               status=WalletStatus.ACTIVE, external_wallet_address="0xtreasury", kyc_verified=True,
                               currency="USD", cached_balance_minor=20000)
        self.lagoon_wallet = Wallet(id=uuid4(), clinic_id=self.lagoon.id, wallet_type=WalletType.CLINIC,
                                    status=WalletStatus.ACTIVE, external_wallet_address="0xlagoon", kyc_verified=True,
                                    currency="USD", cached_balance_minor=0)
        self.db.add_all([self.treasury, self.lagoon_wallet])
        await self.db.commit()
        self.rung = AsyncMock()
        for active in (patch.object(line_queue, "ring_account_emails", self.rung),
                       patch("app.services.billing.funding_service.invalidate_billing_scope", AsyncMock())):
            active.start()
            self.addCleanup(active.stop)

    def service(self, wallet, *, amount="500", fee="13.93", **record):
        """ToroForge: the payment record for TX1, and the wallet's Toronet balance with the deposit in it."""
        found = {"TX_ID": "TX1", "TX_Currency": "USD", "TX_Address": wallet.external_wallet_address,
                 "TX_Amount": amount, **({"TX_Fee": fee} if fee is not None else {}), **record}
        client = SimpleNamespace(
            initialize_payment=AsyncMock(return_value={"result": True, "data": [{"TX_ID": "TX1"}]}),
            get_address_balance=AsyncMock(return_value={
                "result": True, "bal_dollar": f"{wallet.cached_balance_minor / 100 + float(amount):.2f}"}),
            get_payment_by_txid=AsyncMock(return_value={"result": True, "data": [found]}),
            client=SimpleNamespace(config=SimpleNamespace(admin="test", adminpwd="test")))
        return ToroForgeFundingService(self.db, client)

    async def top_up(self, wallet, payer, *, checked_by=None, payment_type="card", **record):
        service = self.service(wallet, **record)
        started = await service.initialize_wallet_funding(
            wallet_id=wallet.id, request_id=f"fund-{uuid4()}", amount="500", currency="USD",
            payment_type=payment_type, success_url="https://example.com/ok", cancel_url="https://example.com/no",
            started_by=person(payer))
        payment_id = UUID(started["payment_transaction_id"])
        await service.verify_wallet_deposit(wallet_id=wallet.id, payment_transaction_id=payment_id, txid="TX1",
                                            checked_by=person(checked_by or payer))
        return payment_id, service

    async def emails(self):
        rows = (await self.db.scalars(select(OutboundEmail).order_by(OutboundEmail.created_at))).all()
        return [(row.to_email, row.kind, decode_json_secret(row.data)) for row in rows]

    async def notices(self, user):
        return [(item.kind, item.message, item.dso_id, item.clinic_id, item.clinic_name)
                for item in (await self.bell(user)).items]


class WhoIsToldTests(FundingReceiptTestCase):
    async def test_the_dso_manager_who_paid_gets_the_receipt_and_the_rest_of_the_dso_team_a_notice(self):
        payment_id, _ = await self.top_up(self.treasury, self.bisi)
        [(to, kind, data)] = await self.emails()
        self.assertEqual((to, kind), ("bisi@clinic.example", "funding_receipt"))
        self.rung.assert_awaited_once()  # the worker sends it, after the commit
        said = "The DSO's wallet was topped up with $500.00 by bisi."
        for user in (self.tola, self.dayo):
            self.assertEqual(await self.notices(user), [("wallet_topped_up", said, self.dso.id, None, None)],
                             user.full_name)
        self.assertEqual(await self.notices(self.bisi), [])  # the payer has the email instead
        self.assertEqual(await self.notified(), ["dayo", "tola"])  # nobody at Harbour or Lagoon

    async def test_a_stand_alone_clinics_team_is_told_about_its_own_wallet(self):
        await self.top_up(self.lagoon_wallet, self.ada)
        self.assertEqual([to for to, _, _ in await self.emails()], ["ada@clinic.example"])
        said = "Lagoon's wallet was topped up with $500.00 by ada."
        for user in (self.femi, self.bayo):
            self.assertEqual(await self.notices(user),
                             [("wallet_topped_up", said, None, self.lagoon.id, "Lagoon")], user.full_name)
        self.assertEqual(await self.notified(), ["bayo", "femi"])

    async def test_the_receipt_goes_to_who_paid_even_when_someone_else_confirmed_it(self):
        await self.top_up(self.treasury, self.bisi, checked_by=self.tola)
        self.assertEqual([to for to, _, _ in await self.emails()], ["bisi@clinic.example"])
        self.assertEqual(await self.notified(), ["dayo", "tola"])

    async def test_confirming_it_again_tells_nobody_again(self):
        payment_id, service = await self.top_up(self.treasury, self.bisi)
        await service.verify_wallet_deposit(wallet_id=self.treasury.id, payment_transaction_id=payment_id,
                                            txid="TX1", checked_by=person(self.bisi))
        self.assertEqual(len(await self.emails()), 1)
        self.assertEqual(await self.notified(), ["dayo", "tola"])
        self.rung.assert_awaited_once()

    async def test_a_top_up_that_fails_sends_nothing(self):
        service = self.service(self.treasury)
        started = await service.initialize_wallet_funding(
            wallet_id=self.treasury.id, request_id="fund-failed", amount="500", currency="USD", payment_type="card",
            success_url="https://example.com/ok", cancel_url="https://example.com/no", started_by=person(self.bisi))
        await service.record_verified_funding_failure(
            payment_transaction_id=UUID(started["payment_transaction_id"]), reason="Card declined",
            by=person(self.bisi))
        self.assertEqual((await self.emails(), await self.notified()), ([], []))
        self.rung.assert_not_awaited()

    async def test_a_payer_who_left_gets_no_email_and_the_team_is_still_told(self):
        self.bisi.is_active = False
        await self.db.commit()
        await self.top_up(self.treasury, self.bisi, checked_by=self.tola)
        self.assertEqual(await self.emails(), [])
        self.rung.assert_not_awaited()
        self.assertEqual(await self.notified(), ["dayo", "tola"])

    async def test_a_top_up_from_before_receipts_has_no_payer_and_tells_the_whole_team(self):
        payment_id, service = await self.top_up(self.treasury, self.bisi, fee=None)
        await self.db.execute(UserNotification.__table__.delete())
        await self.db.execute(OutboundEmail.__table__.delete())
        payment = await self.db.get(PaymentTransaction, payment_id)
        payment.started_by_user_id = None
        await self.db.commit()
        self.assertFalse(await funding_receipts.tell(self.db, payment=payment, wallet=self.treasury))
        await self.db.commit()
        self.assertEqual(await self.emails(), [])
        self.assertEqual(await self.notices(self.bisi),
                         [("wallet_topped_up", "The DSO's wallet was topped up with $500.00.", self.dso.id, None, None)])

    async def test_should_telling_fail_the_wallet_is_still_credited(self):
        with patch.object(funding_receipts, "_tell", AsyncMock(side_effect=RuntimeError("broken"))), \
                self.assertLogs("app.services.billing.funding_receipts", "ERROR"):
            payment_id, _ = await self.top_up(self.treasury, self.bisi)
        payment = await self.db.get(PaymentTransaction, payment_id, populate_existing=True)
        self.assertEqual((payment.status, payment.provider_fee_minor), (PaymentTransactionStatus.SUCCEEDED, 1393))
        self.assertEqual((await self.db.get(Wallet, self.treasury.id, populate_existing=True)).cached_balance_minor, 70000)
        self.assertEqual((await self.emails(), await self.notified()), ([], []))
        self.rung.assert_not_awaited()

    async def test_a_notice_half_written_when_telling_fails_is_undone_with_it(self):
        async def half(db, *, payment, wallet):
            db.add(UserNotification(id=uuid4(), user_id=self.tola.id, kind="wallet_topped_up", dso_id=self.dso.id,
                                    message="half"))
            await db.flush()
            raise RuntimeError("broken after a notice")
        with patch.object(funding_receipts, "_tell", half), self.assertLogs("app.services.billing.funding_receipts"):
            await self.top_up(self.treasury, self.bisi)
        self.assertEqual(await self.notified(), [])
        self.assertEqual((await self.db.get(Wallet, self.treasury.id, populate_existing=True)).cached_balance_minor, 70000)


class WhatTheReceiptSaysTests(FundingReceiptTestCase):
    async def test_the_receipt_adds_toroforges_fee_to_the_total(self):
        from app.config import settings
        with patch.object(settings, "funding_card_fee_rate", __import__("decimal").Decimal("0.003")):
            payment_id, _ = await self.top_up(self.lagoon_wallet, self.ada, amount="501.50")
        payment = await self.db.get(PaymentTransaction, payment_id)
        self.assertEqual((payment.amount_minor, payment.fee_minor, payment.provider_fee_minor), (50000, 150, 1393))
        self.assertEqual(payment.started_by_user_id, self.ada.id)
        [(_, _, data)] = await self.emails()
        paid = payment.succeeded_at.replace(tzinfo=timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("Africa/Lagos"))
        self.assertEqual(data, {
            "name": "ada", "email": "ada@clinic.example", "receipt_number": str(payment_id),
            "paid_on": f"{paid.day} {paid:%B %Y}", "paid_at": f"{paid.day} {paid:%b %Y}, {paid:%H:%M} WAT",
            "method": "Card", "wallet": "Lagoon", "wallet_kind": "Clinic wallet", "amount": "$500.00",
            "fee": "$1.50", "processing_fee": "$13.93", "total": "$515.43", "balance_after": "$500.00",
            "reference": "TX1", "link": settings.frontend_base_url})
        self.assertEqual(messages.render("funding_receipt", data).attachments[0].filename,
                         f"FumiSync-receipt-{str(payment_id)[:8]}.pdf")

    async def test_the_dsos_receipt_names_the_dso_in_utc(self):
        await self.top_up(self.treasury, self.bisi, payment_type="bank")
        [(_, _, data)] = await self.emails()
        self.assertEqual((data["wallet"], data["wallet_kind"], data["method"], data["balance_after"]),
                         ("Bright Smiles", "DSO wallet", "Bank transfer", "$700.00"))
        self.assertTrue(data["paid_at"].endswith(" UTC"), data["paid_at"])

    async def test_no_fee_from_toroforge_means_none_on_the_receipt(self):
        payment_id, _ = await self.top_up(self.treasury, self.bisi, fee=None)
        self.assertIsNone((await self.db.get(PaymentTransaction, payment_id)).provider_fee_minor)
        [(_, _, data)] = await self.emails()
        self.assertEqual((data["processing_fee"], data["total"]), (None, "$500.00"))


class BellTests(FundingReceiptTestCase):
    async def test_a_dso_wallet_notice_is_read_cleared_and_hidden_like_any_other(self):
        from app.services import notification_service
        await self.top_up(self.treasury, self.bisi)
        [item] = (await self.bell(self.dayo)).items
        self.assertEqual((await notification_service.mark_notification_read(
            self.db, user_id=self.dayo.id, notification_id=item.id)).clinic_id, None)
        self.assertEqual((await self.bell(self.dayo, unread_only=True)).items, [])
        await notification_service.clear_notification(self.db, user_id=self.tola.id,
                                                       notification_id=(await self.bell(self.tola)).items[0].id)
        self.assertEqual((await self.bell(self.tola)).items, [])
        # Someone who leaves the DSO stops seeing it.
        from app.models.entities import RoleAssignment
        for role in (await self.db.scalars(select(RoleAssignment).where(RoleAssignment.user_id == self.dayo.id))).all():
            role.is_active = False
        await self.db.commit()
        self.assertEqual((await self.bell(self.dayo)).items, [])

    async def test_the_database_takes_a_notice_about_a_dso_but_not_one_about_nothing(self):
        from sqlalchemy.exc import IntegrityError
        self.db.add(UserNotification(id=uuid4(), user_id=self.tola.id, kind="wallet_topped_up", message="about nothing"))
        with self.assertRaises(IntegrityError):
            await self.db.commit()


if __name__ == "__main__":
    unittest.main()
