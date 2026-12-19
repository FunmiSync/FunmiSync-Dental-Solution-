"""Emails about a person's account and team, and the codes some of them carry.

The owner's rules (2026-12-08):
- The API never sends an email: it saves it in an outbox with what it is about, and the worker
  sends it, trying again when the email server fails.
- No code, no account: a sign-up becomes a user only once the emailed code is entered. Google
  sign-ups, and every account that existed before, count as verified.
- A code is 6 digits, works once, and dies after 10 minutes or 5 wrong tries. One address gets at
  most one code email a minute, and five an hour.
- Emails are designed (one layout), and greet people by their full name; a name holds no link.
"""
import re
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import func, select, update

from local_database import close_local_session, local_session
from app.config import settings
from app.controllers.errors import status_code_for
from app.emails import messages
from app.infrastructure import line_queue
from app.infrastructure.email import EmailNotConfigured, build_message, send_email
from app.infrastructure.workers import __main__ as worker_main
from app.infrastructure.workers import appointments as worker
from app.integrations.crm.ghl.adapter import GhlCrm
from app.models.entities import (
    Dso, EmailCode, OutboundEmail, PendingSignup, RoleAssignment, RoleType, ScopeType, Users,
)
from app.schemas.api import cliniccreate
from app.security.encryption import decode_json_secret
from app.services import account_emails, email_codes, invite_service, registration, signup
from app.services.auth import authentication, password_reset
from app.services.errors import AuthenticationFailed, InvalidRequest, TooManyRequests

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def fake_hash(password):  # bcrypt costs a quarter second; its own tests cover it
    return "hashed:" + password


def fake_verify(password, hashed_password):
    return hashed_password == "hashed:" + password


SAMPLES = {
    "signup_code": dict(name="Ezra Cole", code="482913"),
    "password_reset_code": dict(email="ezra@clinic.com", code="071554"),
    "google_sign_in_note": dict(email="ade@gmail.com"),
    "password_changed": dict(email="ezra@clinic.com", when="8 December 2026 at 14:05 UTC"),
    "invite": dict(inviter="Ezra Cole", inviter_email="ezra@clinic.com", team="Harbour Dental", role="Manager",
                   email="ade@gmail.com", expires_on="11 December 2026",
                   link="https://app.fumisync.test/accept-invite?token=abc&email=ade%40gmail.com"),
    "clinic_registered": dict(name="Ezra Cole", clinic="Harbour Dental", practice_system="Open Dental",
                              crm="GoHighLevel", link="https://app.fumisync.test/clinic/1/settings"),
    "install_key": dict(it_name="Sam Patel", sender="Ezra Cole", clinic="Harbour Dental", practice_system="Dentrix",
                        key="7F3K-Q9LM-2WXR-8HDP", download_url="https://downloads.fumisync.test/sync-program.exe"),
    "dental_server_connected": dict(name="Ezra Cole", clinic="Harbour Dental", practice_system="Dentrix",
                                    crm="GoHighLevel", link="https://app.fumisync.test/clinic/1/settings"),
    "clinic_switched_off": dict(name="Tola Adeyemi", who="Ade Bello", who_email="ade@clinic.com",
                                clinic="Harbour Dental", when="9 December 2026 at 14:05 (Africa/Lagos)",
                                sending="FumiSync is moving the sending to Marina Dental's keys.",
                                link="https://app.fumisync.test"),
    "clinic_switched_on": dict(name="Tola Adeyemi", who="Ade Bello", who_email="ade@clinic.com",
                               clinic="Harbour Dental", when="10 December 2026 at 09:30 (Africa/Lagos)",
                               happens="Its appointments are syncing again, starting with the changes made while it "
                                       "was off.",
                               crm_note="Anything booked or changed in GoHighLevel while it was off was not received: "
                                        "save it again in GoHighLevel to sync it.",
                               link="https://app.fumisync.test"),
    "funding_receipt": dict(name="Tola Adeyemi", email="tola@clinic.com",
                            receipt_number="3f2a9c1e-7b4d-4c2a-9e1f-5a6b7c8d9e0f", paid_on="10 December 2026",
                            paid_at="10 Dec 2026, 14:03 UTC", method="Card", wallet="Bright Smiles",
                            wallet_kind="DSO wallet", amount="$500.00", fee="$1.50", processing_fee="$13.93",
                            total="$515.43", balance_after="$1,250.00", reference="TX1",
                            link="https://app.fumisync.test"),
    "eligibility_to_fix": dict(name="Ade Bello", clinic="Harbour Dental", practice_system="Dentrix", total=3,
                               days=[["Today, Fri 18 Dec", 2], ["Sun 20 Dec", 1]],
                               link="https://app.fumisync.test/clinic/1/eligibility"),
}


class MessageTests(unittest.TestCase):
    def test_every_message_exists_with_a_sample(self):
        self.assertEqual(set(SAMPLES), set(messages.MESSAGES))

    def test_every_email_carries_the_never_asks_line_support_and_address_in_both_forms(self):
        for kind, data in SAMPLES.items():
            email = messages.render(kind, data)
            for line in (messages.NEVER_ASKS, messages.SUPPORT, messages.ADDRESS):
                with self.subTest(kind=kind, line=line):
                    self.assertIn(line, email.text)
                    self.assertIn(line, email.html)
            self.assertIn('Fumi<span style="color:#3B82F6;">Sync</span>', email.html)  # the wordmark, as text

    def test_what_people_typed_shows_as_text_never_as_markup(self):
        # A clinic's name is typed by whoever registers it, and goes into emails to others.
        email = messages.render("clinic_registered", {**SAMPLES["clinic_registered"],
                                                      "clinic": '<a href="https://evil.example">Refund</a>'})
        self.assertNotIn('<a href="https://evil.example">', email.html)
        self.assertIn("&lt;a href=&quot;https://evil.example&quot;&gt;Refund&lt;/a&gt;", email.html)

    def test_a_line_break_in_a_name_cannot_add_email_headers(self):
        email = messages.render("clinic_registered", {**SAMPLES["clinic_registered"], "clinic": "Harbour\nBcc: x@evil.example"})
        self.assertNotIn("\n", email.subject)
        message = build_message(to="a@b.example", subject=email.subject, body=email.text, html=email.html)
        self.assertIsNone(message["Bcc"])

    def test_an_installed_systems_registration_email_asks_for_the_install_not_a_computer(self):
        email = messages.render("clinic_registered", {**SAMPLES["clinic_registered"], "practice_system": "Dentrix",
                                                      "installed": True})
        self.assertIn("Have the sync program installed on the server where Dentrix runs", email.text)
        self.assertIn("match its chairs to your GoHighLevel calendars", email.text)
        self.assertNotIn("API service", email.text)
        self.assertIn("API service", messages.render("clinic_registered", SAMPLES["clinic_registered"]).text)

    def test_the_install_key_email_gives_the_key_the_steps_and_the_programs_windows_name(self):
        email = messages.render("install_key", SAMPLES["install_key"])
        self.assertEqual(email.subject, "Install key for Harbour Dental's Dentrix server")
        self.assertIn("Hi Sam Patel, Ezra Cole at Harbour Dental asked FumiSync to send you this.", email.text)
        self.assertIn("7F3K-Q9LM-2WXR-8HDP", email.text)
        self.assertIn("font-size:34px", email.html)  # the key, large
        self.assertIn("“NexHealth Synchronizer”", email.text)  # the one place the partner is named
        self.assertIn("https://downloads.fumisync.test/sync-program.exe", email.text)
        sent_by_us = messages.render("install_key", {**SAMPLES["install_key"], "sender": None, "download_url": None})
        self.assertIn("Hi Sam Patel, Harbour Dental is connecting its dental system to FumiSync and named you as its IT "
                      "contact.", sent_by_us.text)
        self.assertNotIn("Download", sent_by_us.text)

    def test_the_server_connected_email_asks_to_match_the_chairs(self):
        email = messages.render("dental_server_connected", SAMPLES["dental_server_connected"])
        self.assertEqual(email.subject, "Harbour Dental's Dentrix server is connected")
        self.assertIn("pick the GoHighLevel calendar each Dentrix chair books onto", email.text)
        self.assertIn("https://app.fumisync.test/clinic/1/settings", email.text)

    def test_the_switched_off_email_carries_the_sending_line_only_when_there_is_one(self):
        line = SAMPLES["clinic_switched_off"]["sending"]
        email = messages.render("clinic_switched_off", SAMPLES["clinic_switched_off"])
        self.assertEqual(email.subject, "Harbour Dental was switched off on FumiSync")
        self.assertIn("Hi Tola Adeyemi, Ade Bello (ade@clinic.com) switched off Harbour Dental on 9 December 2026 at "
                      "14:05 (Africa/Lagos). Its appointments have stopped syncing.", email.text)
        self.assertIn(line, email.text)
        self.assertIn("Marina Dental&#x27;s keys", email.html)
        email = messages.render("clinic_switched_off", {**SAMPLES["clinic_switched_off"], "sending": None})
        self.assertNotIn("sending", email.text.split("--")[0])

    def test_the_sign_up_code_is_in_the_subject_and_large_in_the_email(self):
        email = messages.render("signup_code", SAMPLES["signup_code"])
        self.assertEqual(email.subject, "Your FumiSync code: 482913")
        self.assertIn("Hi Ezra Cole, enter this code in FumiSync to confirm your email address:", email.text)
        self.assertIn("font-size:34px", email.html)
        self.assertIn("It works once and expires in 10 minutes.", email.text)

    def test_the_minutes_the_emails_promise_are_the_codes_real_lifetime(self):
        self.assertEqual(timedelta(minutes=messages.CODE_MINUTES), email_codes.CODE_LIFETIME)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def test_the_email_comes_from_fumisync_with_replies_to_support_and_both_forms(self):
        with patch.multiple(settings, email_from="FumiSync <notifications@notify.fumisync.com>",
                            email_reply_to="support@fumisync.com"):
            message = build_message(to="ade@gmail.com", subject="Hi", body="text", html="<p>html</p>")
        self.assertEqual(message["From"], "FumiSync <notifications@notify.fumisync.com>")
        self.assertEqual(message["Reply-To"], "support@fumisync.com")
        self.assertTrue(message["Message-ID"].endswith("@notify.fumisync.com>"))
        self.assertEqual([part.get_content_type() for part in message.iter_parts()], ["text/plain", "text/html"])

    async def test_without_email_settings_nothing_is_sent(self):
        with patch.multiple(settings, smtp_host=None), self.assertRaises(EmailNotConfigured):
            await send_email(to="ade@gmail.com", subject="Hi", body="text")


class AccountEmailTestCase(unittest.IsolatedAsyncioTestCase):
    """A database of our own, a clock the test moves, and an email server that records."""

    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        self.now = NOW
        self.sent = []
        self.send = AsyncMock(side_effect=self.record)
        self.ring = AsyncMock()

        @asynccontextmanager
        async def session():
            yield self.db

        patches = [patch.object(account_emails, "send_email", self.send),
                   patch.object(line_queue, "ring_account_emails", self.ring),
                   patch.object(worker, "worker_session", session),
                   patch.object(signup, "hashpassword", fake_hash), patch.object(signup, "verify_password", fake_verify),
                   patch.object(password_reset, "hashpassword", fake_hash),
                   patch.object(authentication, "verify_password", fake_verify)]
        patches += [patch.object(module, "_now", lambda: self.now)
                    for module in (account_emails, email_codes, signup, password_reset)]
        for active in patches:
            active.start()
            self.addCleanup(active.stop)

    async def record(self, *, to, subject, body, html=None, reply_to=None, attachments=()):
        self.sent.append(SimpleNamespace(to=to, subject=subject, text=body, html=html, attachments=attachments))

    def later(self, **delta):
        self.now += timedelta(**delta)

    async def deliver(self):
        """What the worker does when rung."""
        return await worker.send_account_emails()

    async def rows(self, model, **filters):
        # Fresh from the database: the worker writes with plain UPDATEs, which a loaded row does not see.
        return (await self.db.scalars(select(model).filter_by(**filters)
                                      .execution_options(populate_existing=True))).all()

    def code_sent_to(self, to):
        """The code in the newest email to this address."""
        return re.search(r"^    (\d{6})$", [email for email in self.sent if email.to == to][-1].text, re.M).group(1)

    async def user(self, name, *, email=None, password="old-password", **values):
        row = Users(id=uuid4(), full_name=name, email=email or f"{name.split()[0].lower()}@clinic.example",
                    password=fake_hash(password), **values)
        self.db.add(row)
        await self.db.commit()
        return row


class OutboxTests(AccountEmailTestCase):
    async def queue(self, kind="password_changed", to="ezra@clinic.com", **options):
        email = await account_emails.queue(self.db, to=to, kind=kind, data=options.pop("data", SAMPLES[kind]), **options)
        await self.db.commit()
        return email

    async def test_a_receipt_is_sent_with_its_pdf(self):
        await self.queue(kind="funding_receipt", to="tola@clinic.com")
        self.assertEqual((await self.deliver())["sent"], 1)
        [sent] = self.sent
        self.assertEqual(sent.subject, "Your FumiSync receipt: $500.00 added to Bright Smiles")
        [pdf] = sent.attachments
        self.assertEqual(pdf.filename, "FumiSync-receipt-3f2a9c1e.pdf")
        self.assertTrue(pdf.data.startswith(b"%PDF-"))

    async def test_the_api_only_saves_the_email_and_the_worker_sends_it(self):
        email = await self.queue()
        self.send.assert_not_awaited()  # saving it sends nothing
        self.assertEqual(await self.deliver(), {"sent": 1, "failed": 0, "dropped": 0, "more_due": False})
        [sent] = self.sent
        self.assertEqual((sent.to, sent.subject), ("ezra@clinic.com", "Your FumiSync password was changed"))
        self.assertIn("8 December 2026 at 14:05 UTC", sent.text)
        await self.db.refresh(email)
        self.assertEqual((email.sent_at is not None, email.next_attempt_at, email.data), (True, None, None))
        self.assertEqual(await self.deliver(), {"sent": 0, "failed": 0, "dropped": 0, "more_due": False})  # once only

    async def test_the_code_is_never_kept_readable_in_the_database(self):
        email = await self.queue("signup_code", data={"name": "Ezra Cole", "code": "482913"})
        self.assertNotIn("482913", email.data)
        self.assertEqual(decode_json_secret(email.data)["code"], "482913")

    async def test_a_failed_delivery_is_tried_again_soon_and_goes_when_the_server_is_back(self):
        email = await self.queue()
        self.send.side_effect = ConnectionError("Resend is down")
        self.assertEqual((await self.deliver())["failed"], 1)
        await self.db.refresh(email)
        self.assertEqual((email.attempts, email.last_error), (1, "Resend is down"))
        self.later(seconds=29)
        self.assertEqual((await self.deliver())["failed"], 0)  # not yet due
        self.send.side_effect = self.record
        self.later(seconds=1)
        self.assertEqual((await self.deliver())["sent"], 1)
        self.assertEqual(len(self.sent), 1)

    async def test_after_every_retry_fails_it_is_given_up_and_logged(self):
        email = await self.queue()
        self.send.side_effect = ConnectionError("refused")
        for wait in account_emails.RETRY_AFTER:
            await self.deliver()
            self.later(seconds=wait.total_seconds())
        with self.assertLogs("app.services.account_emails", "ERROR"):
            await self.deliver()
        await self.db.refresh(email)
        self.assertEqual((email.attempts, email.next_attempt_at, email.data), (len(account_emails.RETRY_AFTER) + 1, None, None))
        self.later(days=1)
        await self.deliver()
        self.assertEqual(self.send.await_count, len(account_emails.RETRY_AFTER) + 1)

    async def test_email_not_set_up_uses_no_try(self):
        email = await self.queue()
        self.send.side_effect = EmailNotConfigured("Email is not set up")
        await self.deliver()
        await self.db.refresh(email)
        self.assertEqual((email.attempts, email.last_error), (0, "Email is not set up"))
        self.later(minutes=4)
        await self.deliver()
        self.assertEqual(self.send.await_count, 1)  # looked at again after 5 minutes, not before

    async def test_a_code_not_sent_before_it_expires_is_dropped_not_sent_late(self):
        await self.queue("signup_code", expires_at=self.now + email_codes.CODE_LIFETIME)
        self.send.side_effect = EmailNotConfigured("Email is not set up")
        for _ in range(2):  # 12:00 and 12:05: email not set up yet
            await self.deliver()
            self.later(minutes=5)
        self.send.side_effect = self.record  # set up at 12:10, as the code dies
        with self.assertLogs("app.services.account_emails", "WARNING"):
            self.assertEqual((await self.deliver())["dropped"], 1)
        self.assertEqual(self.sent, [])
        [email] = await self.rows(OutboundEmail)
        self.assertEqual((email.data, email.last_error), (None, account_emails.TOO_LATE))

    async def test_a_new_code_replaces_the_email_of_the_old_one_still_waiting(self):
        await self.queue("signup_code", data={"name": "Ezra", "code": "111111"}, replace_key="signup_code")
        await self.queue("signup_code", data={"name": "Ezra", "code": "222222"}, replace_key="signup_code")
        await self.queue("signup_code", to="ade@gmail.com", data={"name": "Ade", "code": "333333"}, replace_key="signup_code")
        await self.deliver()
        self.assertEqual(sorted(email.subject[-6:] for email in self.sent), ["222222", "333333"])  # only the newest each

    async def test_an_email_replaced_while_it_was_being_sent_is_not_tried_again(self):
        # Resend fails on the old code's email just as the person asks for a new code: only the
        # new code goes out, the old one is not retried behind it.
        await self.queue("signup_code", data={"name": "Ezra", "code": "111111"}, replace_key="signup_code")

        async def new_code_asked_meanwhile(**_):
            self.send.side_effect = self.record
            await self.queue("signup_code", data={"name": "Ezra", "code": "222222"}, replace_key="signup_code")
            raise ConnectionError("timed out")

        self.send.side_effect = new_code_asked_meanwhile
        await self.deliver()
        for _ in range(4):
            self.later(minutes=1)
            await self.deliver()
        self.assertEqual([email.subject[-6:] for email in self.sent], ["222222"])
        old = next(row for row in await self.rows(OutboundEmail) if row.sent_at is None)
        self.assertEqual((old.next_attempt_at, old.last_error), (None, account_emails.REPLACED))  # says why

    async def test_two_workers_never_both_take_the_same_email(self):
        email = await self.queue()
        self.assertTrue(await account_emails._claim(self.db, email.id))
        self.assertFalse(await account_emails._claim(self.db, email.id))
        self.later(minutes=2)  # the first worker died with it: another takes it after
        self.assertTrue(await account_emails._claim(self.db, email.id))

    async def test_a_message_that_cannot_be_built_is_dropped_not_retried(self):
        await self.queue("invite", data={"inviter": "Ezra"})  # most of what it needs is missing
        with self.assertLogs("app.services.account_emails", "ERROR"):
            self.assertEqual((await self.deliver())["dropped"], 1)
        self.later(hours=1)
        self.assertEqual(await self.deliver(), {"sent": 0, "failed": 0, "dropped": 0, "more_due": False})
        self.send.assert_not_awaited()

    async def test_a_message_that_does_not_exist_is_refused_when_queued(self):
        with self.assertRaises(KeyError):
            await account_emails.queue(self.db, to="ezra@clinic.com", kind="welcome", data={})

    async def test_finished_emails_are_forgotten_after_30_days_and_waiting_ones_kept(self):
        await self.queue()
        await self.deliver()
        self.send.side_effect = EmailNotConfigured("not set up")
        waiting = await self.queue(to="ade@gmail.com")
        await self.deliver()
        await self.db.execute(update(OutboundEmail).values(created_at=self.now - timedelta(days=31)))
        await self.db.commit()
        self.assertEqual(await account_emails.drop_old(self.db), 1)
        self.assertEqual([row.id for row in await self.rows(OutboundEmail)], [waiting.id])

    async def test_the_sweep_rings_the_worker_for_an_email_whose_ring_was_lost(self):
        await self.queue()
        with patch.object(worker.clinic_line, "wake_waiting_clinics", AsyncMock(return_value=[])), \
             patch.object(worker.practice_changes, "look_after_changes", AsyncMock(return_value={"stopped": 0, "checked": 0})):
            await worker.sweep()
        self.ring.assert_awaited_once()

    def test_the_worker_serves_account_emails_first_when_it_starts(self):
        # A person is at the code screen: in the emails process, apart from the clinics' work
        # (test_worker_start), and first in it; after that its queues take turns (test_clinic_line).
        self.assertEqual(worker_main.ROLES["emails"][0], "account_emails")
        self.assertNotIn("account_emails", worker_main.ROLES["clinics"])


class CodeTests(AccountEmailTestCase):
    EMAIL = "ezra@clinic.com"

    async def issue(self, purpose=email_codes.SIGNUP):
        code = await email_codes.issue_code(self.db, purpose=purpose, email=self.EMAIL)
        await self.db.commit()
        return code

    async def check(self, code, purpose=email_codes.SIGNUP):
        await email_codes.check_code(self.db, purpose=purpose, email=self.EMAIL, code=code)
        await self.db.commit()

    async def test_a_code_is_6_digits_and_works_once(self):
        code = await self.issue()
        self.assertRegex(code, r"^\d{6}$")
        await self.check(code)
        with self.assertRaisesRegex(InvalidRequest, "no longer works"):
            await self.check(code)

    async def test_the_database_keeps_no_readable_code(self):
        code = await self.issue()
        [row] = await self.rows(EmailCode)
        self.assertNotIn(code, row.code_hash)

    async def test_a_code_for_one_purpose_does_not_work_for_another(self):
        code = await self.issue(email_codes.SIGNUP)
        await self.issue(email_codes.PASSWORD_RESET)
        with self.assertRaises(InvalidRequest):
            await self.check(code, email_codes.PASSWORD_RESET)

    async def test_wrong_codes_are_counted_and_the_fifth_kills_the_code(self):
        code = await self.issue()
        wrong = f"{(int(code) + 1) % 10**6:06d}"
        for _ in range(4):
            with self.assertRaisesRegex(InvalidRequest, "wrong"):
                await self.check(wrong)
        with self.assertRaisesRegex(TooManyRequests, "Too many wrong codes"):
            await self.check(wrong)
        with self.assertRaises(InvalidRequest):
            await self.check(code)  # even the right one: 5 guesses is all anyone gets

    async def test_a_new_code_gets_its_own_five_tries(self):
        # Someone mistypes four times, then asks for a new code: they get five tries at it.
        code = await self.issue()
        for _ in range(4):
            with self.assertRaises(InvalidRequest):
                await self.check(f"{(int(code) + 1) % 10**6:06d}")
        self.later(minutes=1)
        code = await self.issue()
        with self.assertRaisesRegex(InvalidRequest, "wrong"):
            await self.check(f"{(int(code) + 1) % 10**6:06d}")
        await self.check(code)

    async def test_a_code_dies_after_10_minutes(self):
        code = await self.issue()
        self.later(minutes=10)
        with self.assertRaisesRegex(InvalidRequest, "expired"):
            await self.check(code)

    async def test_a_code_that_expires_while_its_check_waits_its_turn_is_expired(self):
        # Codex review, 2026-12-09: another check of the same address held the row; this one
        # started a second before the code expired and got the row a second after.
        code = await self.issue()
        self.later(minutes=10, seconds=-1)
        take_row = email_codes._row

        async def waits_its_turn(*args):
            self.later(seconds=2)
            return await take_row(*args)
        with patch.object(email_codes, "_row", waits_its_turn), self.assertRaisesRegex(InvalidRequest, "expired"):
            await self.check(code)

    async def test_only_the_newest_code_works(self):
        old = await self.issue()
        self.later(minutes=1)
        new = await self.issue()
        if old != new:
            with self.assertRaises(InvalidRequest):
                await self.check(old)
        await self.check(new)

    async def test_one_code_email_a_minute_and_five_an_hour(self):
        await self.issue()
        with self.assertRaisesRegex(TooManyRequests, "wait 60 seconds"):
            await self.issue()
        self.later(seconds=59)
        with self.assertRaisesRegex(TooManyRequests, "wait 1 seconds"):
            await self.issue()
        for _ in range(4):
            self.later(minutes=1)
            await self.issue()
        self.later(minutes=1)
        with self.assertRaisesRegex(TooManyRequests, "Try again in 55 minutes"):
            await self.issue()  # the sixth this hour
        self.later(minutes=55)
        await self.issue()


class SignupTests(AccountEmailTestCase):
    EMAIL = "ezra@clinic.com"

    async def start(self, password="ezra-password", name="Ezra Cole", email=EMAIL):
        return await signup.start(self.db, full_name=name, email=email, password=password)

    async def verify(self, code, password="ezra-password", email=EMAIL):
        return await signup.verify(self.db, email=email, code=code, password=password)

    async def users(self):
        return await self.db.scalar(select(func.count()).select_from(Users))

    async def test_no_account_exists_until_the_code_is_entered(self):
        answer = await self.start(email=" Ezra@Clinic.com ")
        self.assertEqual(answer, {"message": f"We sent a 6-digit code to {self.EMAIL}. Enter it to finish signing up.",
                                  "email": self.EMAIL, "code_expires_in": 600, "resend_after": 60})
        self.assertEqual(await self.users(), 0)
        self.send.assert_not_awaited()  # the API saved the email; the worker sends it
        self.ring.assert_awaited_once()
        await self.deliver()
        [email] = self.sent
        self.assertEqual(email.to, self.EMAIL)
        self.assertIn("Hi Ezra Cole,", email.text)

        user = await self.verify(self.code_sent_to(self.EMAIL))
        self.assertEqual((user.full_name, user.email, user.password), ("Ezra Cole", self.EMAIL, fake_hash("ezra-password")))
        self.assertEqual(await self.rows(PendingSignup), [])
        with self.assertRaisesRegex(InvalidRequest, "No sign-up is waiting"):
            await self.verify(self.code_sent_to(self.EMAIL))  # used: the account exists once

    async def test_a_wrong_code_creates_no_account(self):
        await self.start()
        await self.deliver()
        right = self.code_sent_to(self.EMAIL)
        with self.assertRaises(InvalidRequest):
            await self.verify(f"{(int(right) + 1) % 10**6:06d}")
        self.assertEqual(await self.users(), 0)

    async def test_someone_signing_up_again_with_the_same_email_cannot_take_the_account(self):
        # Someone signs up with Ezra's email and their own password after Ezra did. The new code
        # still goes to Ezra's inbox; Ezra enters it with Ezra's password, and must not end up
        # with an account the other person can log in to.
        await self.start(password="ezra-password")
        self.later(minutes=1)
        await self.start(password="intruder-password")
        await self.deliver()
        with self.assertRaisesRegex(InvalidRequest, "started again"):
            await self.verify(self.code_sent_to(self.EMAIL), password="ezra-password")
        self.assertEqual(await self.users(), 0)

        self.later(minutes=1)
        await self.start(password="ezra-password")  # Ezra signs up again
        await self.deliver()
        user = await self.verify(self.code_sent_to(self.EMAIL), password="ezra-password")
        self.assertEqual(user.password, fake_hash("ezra-password"))

    async def test_an_email_with_an_account_cannot_sign_up_again(self):
        await self.user("Ezra Cole", email=self.EMAIL)
        with self.assertRaisesRegex(InvalidRequest, "already exist"):
            await self.start()
        self.assertEqual(await self.rows(OutboundEmail), [])

    async def test_signing_up_again_within_a_minute_is_refused_and_changes_nothing(self):
        await self.start(password="first-password")
        with self.assertRaisesRegex(TooManyRequests, "wait"):
            await self.start(password="second-password")
        [pending] = await self.rows(PendingSignup)
        self.assertEqual(pending.password, fake_hash("first-password"))

    async def login(self, password, email=EMAIL):
        return await authentication.authenticate_with_password(self.db, email=email, password=password,
                                                               client_ip="127.0.0.1")

    async def test_logging_in_before_entering_the_code_says_finish_signing_up_with_a_new_code(self):
        prefix = "app.services.auth.authentication."
        with patch(prefix + "get_redis_attempts", AsyncMock(return_value=0)), \
             patch("app.services.auth.login_attempts.increment_attempts_with_key", AsyncMock(return_value=1)) as failed:
            await self.start()
            await self.deliver()
            self.later(minutes=2)
            with self.assertRaisesRegex(signup.EmailNotVerified, "Finish signing up") as raised:
                await self.login("ezra-password")
            self.assertEqual(status_code_for(raised.exception), 403)
            failed.assert_not_awaited()  # not a failed login
            await self.deliver()
            self.assertEqual(len(self.sent), 2)
            await self.verify(self.code_sent_to(self.EMAIL))  # the new code works

    async def test_a_wrong_password_for_a_waiting_sign_up_is_a_failed_login(self):
        with patch("app.services.auth.authentication.get_redis_attempts", AsyncMock(return_value=0)), \
             patch("app.services.auth.login_attempts.increment_attempts_with_key", AsyncMock(return_value=1)) as failed:
            await self.start()
            with self.assertRaises(AuthenticationFailed):
                await self.login("guess")
            failed.assert_awaited_once()
        self.assertEqual(len(await self.rows(OutboundEmail)), 1)  # no code for a wrong password

    async def test_a_login_within_a_minute_of_signing_up_says_finish_but_sends_no_second_code(self):
        with patch("app.services.auth.authentication.get_redis_attempts", AsyncMock(return_value=0)):
            await self.start()
            with self.assertRaises(signup.EmailNotVerified):
                await self.login("ezra-password")
        self.assertEqual(len(await self.rows(OutboundEmail)), 1)  # the first code still works

    async def test_a_google_sign_up_takes_an_email_whose_code_was_never_entered(self):
        await self.start(email="ade@gmail.com", name="Someone Else")
        await self.deliver()
        user = await registration.create_google_user(
            self.db, full_name=None, google_user={"sub": "google-1", "email": "ade@gmail.com", "name": "Ade  Bola"})
        self.assertEqual((user.full_name, user.auth_provider), ("Ade Bola", "google"))
        self.assertEqual(await self.rows(PendingSignup), [])
        with self.assertRaises(InvalidRequest):
            await self.verify(self.code_sent_to("ade@gmail.com"), email="ade@gmail.com")

    async def test_a_google_sign_up_needs_a_proper_name(self):
        for google_name in ("", "Win at evil.com"):
            with self.subTest(google_name=google_name), self.assertRaisesRegex(InvalidRequest, "full name"):
                await registration.create_google_user(
                    self.db, full_name=None, google_user={"sub": "g", "email": "ade@gmail.com", "name": google_name})
        user = await registration.create_google_user(
            self.db, full_name="Ade Bola", google_user={"sub": "g", "email": "ade@gmail.com", "name": ""})
        self.assertEqual(user.full_name, "Ade Bola")

    async def test_a_sign_up_left_for_a_day_is_gone_and_can_start_again(self):
        await self.start()
        await self.deliver()
        code = self.code_sent_to(self.EMAIL)
        self.later(hours=24)
        with self.assertRaisesRegex(InvalidRequest, "No sign-up is waiting"):
            await self.verify(code)
        with patch.object(signup, "_now", lambda: self.now + timedelta(hours=1)):
            await signup.drop_expired(self.db)
        self.assertEqual(await self.rows(PendingSignup), [])
        self.assertEqual(await self.rows(EmailCode), [])
        await self.start()
        await self.deliver()
        await self.verify(self.code_sent_to(self.EMAIL))

    async def test_a_new_code_is_sent_only_for_a_waiting_sign_up(self):
        answer = await signup.resend(self.db, email="nobody@clinic.com")
        self.assertIn("If a sign-up is waiting", answer["message"])
        self.assertEqual(await self.rows(OutboundEmail), [])
        await self.start()
        await self.deliver()
        old = self.code_sent_to(self.EMAIL)
        self.later(minutes=1)
        await signup.resend(self.db, email=self.EMAIL)
        await self.deliver()
        new = self.code_sent_to(self.EMAIL)
        if old != new:
            with self.assertRaises(InvalidRequest):
                await self.verify(old)
        await self.verify(new)


class PasswordResetTests(AccountEmailTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ezra = await self.user("Ezra Cole", email="ezra@clinic.com", token_version=3, refresh_jti="device")

    async def forgot(self, email="ezra@clinic.com"):
        answer = await password_reset.forgot(self.db, email=email)
        self.assertEqual(answer, {"message": password_reset.SENT})  # the same, whatever the email
        await self.deliver()

    async def test_a_reset_code_changes_the_password_signs_out_everywhere_and_says_so(self):
        await self.forgot()
        [email] = self.sent
        self.assertEqual(email.subject, "Reset your FumiSync password")
        await password_reset.reset(self.db, email="ezra@clinic.com", code=self.code_sent_to("ezra@clinic.com"),
                                   new_password="new-password")
        await self.db.refresh(self.ezra)
        self.assertEqual((self.ezra.password, self.ezra.token_version, self.ezra.refresh_jti),
                         (fake_hash("new-password"), 4, None))
        await self.deliver()
        self.assertEqual(self.sent[-1].subject, "Your FumiSync password was changed")
        self.assertIn("was changed on 8 December 2026 at 12:00 UTC", self.sent[-1].text)

    async def test_a_wrong_code_changes_nothing(self):
        await self.forgot()
        right = self.code_sent_to("ezra@clinic.com")
        with self.assertRaises(InvalidRequest):
            await password_reset.reset(self.db, email="ezra@clinic.com", code=f"{(int(right) + 1) % 10**6:06d}",
                                       new_password="new-password")
        await self.db.refresh(self.ezra)
        self.assertEqual(self.ezra.password, fake_hash("old-password"))

    async def refused(self, email="ezra@clinic.com", code="000000"):
        """The answer to a reset that does not go through: its error type, status and words."""
        from app.services.errors import ServiceError
        with self.assertRaises(ServiceError) as caught:
            await password_reset.reset(self.db, email=email, code=code, new_password="new-password")
        return type(caught.exception), str(caught.exception)

    async def test_every_refused_reset_gets_the_same_answer(self):
        # Codex, 2026-12-09: a different answer would tell whether a code was sent to the email,
        # and so whether it has an account, which forgot keeps private.
        await self.user("Ade Bola", email="ade@gmail.com", auth_provider="google")
        await self.forgot("ade@gmail.com")
        await self.forgot("nobody@clinic.com")
        answers = {"no account": await self.refused("nobody@clinic.com"),
                   "a Google account": await self.refused("ade@gmail.com")}
        await self.forgot()
        right = self.code_sent_to("ezra@clinic.com")
        answers["a wrong code"] = await self.refused(code=f"{(int(right) + 1) % 10**6:06d}")
        self.later(minutes=11)
        answers["an expired code"] = await self.refused(code=right)
        self.later(minutes=1)
        await self.forgot()
        right = self.code_sent_to("ezra@clinic.com")
        await password_reset.reset(self.db, email="ezra@clinic.com", code=right, new_password="new-password")
        answers["a used code"] = await self.refused(code=right)
        self.assertEqual(set(answers.values()), {(email_codes.CodeRejected, password_reset.REJECTED)}, answers)

    async def test_an_account_changed_since_its_code_was_sent_gets_the_same_answer(self):
        # The code went to an account with a password, which then moved to Google sign-in.
        await self.forgot()
        right = self.code_sent_to("ezra@clinic.com")
        self.ezra.auth_provider = "google"
        await self.db.commit()
        self.assertEqual(await self.refused(code=right), (email_codes.CodeRejected, password_reset.REJECTED))

    async def test_five_wrong_codes_still_end_the_code_with_the_same_answer(self):
        await self.forgot()
        right = self.code_sent_to("ezra@clinic.com")
        wrong = f"{(int(right) + 1) % 10**6:06d}"
        for _ in range(email_codes.MAX_WRONG_TRIES):
            self.assertEqual(await self.refused(code=wrong), (email_codes.CodeRejected, password_reset.REJECTED))
        self.assertEqual(await self.refused(code=right), (email_codes.CodeRejected, password_reset.REJECTED))
        await self.db.refresh(self.ezra)
        self.assertEqual(self.ezra.password, fake_hash("old-password"))

    async def test_an_email_with_no_account_gets_nothing(self):
        await self.forgot("nobody@clinic.com")
        self.assertEqual(self.sent, [])

    async def test_a_deactivated_account_gets_nothing(self):
        self.ezra.is_active = False
        await self.db.commit()
        await self.forgot()
        self.assertEqual(self.sent, [])

    async def test_a_google_account_gets_a_note_not_a_code(self):
        await self.user("Ade Bola", email="ade@gmail.com", auth_provider="google")
        await self.forgot("ade@gmail.com")
        [email] = self.sent
        self.assertIn("Continue with Google", email.text)
        self.assertIsNone(re.search(r"\d{6}", email.text))
        self.assertEqual(await self.rows(EmailCode, code_hash=None), await self.rows(EmailCode))  # no code exists

    async def test_past_the_limits_the_answer_stays_the_same_and_nothing_more_is_sent(self):
        await self.forgot()
        await self.forgot()  # within the minute: no error, which would tell that the account exists
        self.assertEqual(len(self.sent), 1)


class MyPasswordTests(AccountEmailTestCase):
    """Settings > Security (owner, 2026-12-16): the page took any email typed in it, sent the code
    there and changed that address's account. Signed in, it is only ever the signed-in account."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ezra = await self.user("Ezra Cole", email="ezra@clinic.com", token_version=3, refresh_jti="device")
        self.ade = await self.user("Ade Bola", email="ade@other.com")

    async def send_mine(self, user=None):
        answer = await password_reset.send_my_code(self.db, user_id=(user or self.ezra).id)
        await self.deliver()
        return answer

    async def test_the_code_goes_to_the_signed_in_accounts_own_email_shown_masked(self):
        self.assertEqual(await self.send_mine(), {"message": "We sent a 6-digit code to e•••••ra@clinic.com.",
                                                  "sent_to": "e•••••ra@clinic.com"})
        self.assertEqual([(email.to, email.subject) for email in self.sent],
                         [("ezra@clinic.com", "Reset your FumiSync password")])

    async def test_the_code_changes_the_signed_in_account_and_signs_it_out_everywhere(self):
        await self.send_mine()
        answer = await password_reset.change_my_password(self.db, user_id=self.ezra.id,
                                                         code=self.code_sent_to("ezra@clinic.com"),
                                                         new_password="new-password")
        self.assertEqual(answer, {"message": password_reset.CHANGED})
        await self.db.refresh(self.ezra)
        await self.db.refresh(self.ade)
        self.assertEqual((self.ezra.password, self.ezra.token_version, self.ezra.refresh_jti),
                         (fake_hash("new-password"), 4, None))
        self.assertEqual(self.ade.password, fake_hash("old-password"))
        await self.deliver()
        self.assertEqual((self.sent[-1].to, self.sent[-1].subject),
                         ("ezra@clinic.com", "Your FumiSync password was changed"))

    async def test_a_code_from_another_accounts_email_never_changes_this_one(self):
        # Someone at Ezra's open screen gets a code at their own address: it is not Ezra's code.
        await password_reset.forgot(self.db, email="ade@other.com")
        await self.deliver()
        with self.assertRaises(email_codes.CodeRejected):
            await password_reset.change_my_password(self.db, user_id=self.ezra.id,
                                                    code=self.code_sent_to("ade@other.com"), new_password="new-password")
        await self.db.refresh(self.ezra)
        await self.db.refresh(self.ade)
        self.assertEqual((self.ezra.password, self.ade.password), (fake_hash("old-password"), fake_hash("old-password")))

    async def test_a_wrong_code_says_what_is_wrong(self):
        await self.send_mine()
        right = self.code_sent_to("ezra@clinic.com")
        with self.assertRaises(email_codes.CodeRejected) as caught:
            await password_reset.change_my_password(self.db, user_id=self.ezra.id,
                                                    code=f"{(int(right) + 1) % 10**6:06d}", new_password="new-password")
        self.assertEqual(str(caught.exception), email_codes.WRONG_CODE)  # signed in: nothing to keep private
        await self.db.refresh(self.ezra)
        self.assertEqual(self.ezra.password, fake_hash("old-password"))

    async def test_asking_again_at_once_says_how_long_to_wait(self):
        await self.send_mine()
        with self.assertRaises(TooManyRequests) as caught:
            await self.send_mine()
        self.assertIn("Please wait", str(caught.exception))
        self.assertEqual(len(self.sent), 1)

    async def test_a_google_account_is_told_it_has_no_password_here(self):
        google = await self.user("Kemi Ade", email="kemi@gmail.com", auth_provider="google")
        with self.assertRaises(InvalidRequest) as caught:
            await self.send_mine(google)
        self.assertEqual(str(caught.exception), password_reset.GOOGLE_ACCOUNT)
        self.assertEqual(self.sent, [])

    def test_the_page_cannot_name_an_email(self):
        from app.schemas.api import my_password_change_request
        self.assertEqual(set(my_password_change_request.model_fields), {"code", "new_password"})
        typed = my_password_change_request(code="123 456", new_password="new-password", email="ade@other.com")
        self.assertFalse(hasattr(typed, "email"))  # an email sent anyway is dropped, never read

    def test_an_email_is_shown_masked(self):
        from app.domain.masked_email import masked_email
        self.assertEqual([masked_email(email) for email in ("ezra@clinic.com", "abc@x.com", "a@x.com", "", None, "nope")],
                         ["e•••••ra@clinic.com", "a•••••@x.com", "a•••••@x.com", "", "", "•••••"])


class TeamEmailTests(AccountEmailTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tola = await self.user("Tola Ade", email="tola@clinic.example")
        self.dso = Dso(id=uuid4(), name="Bright Smiles", user_id=self.tola.id)
        self.db.add(self.dso)
        self.db.add(RoleAssignment(id=uuid4(), user_id=self.tola.id, scope_type=ScopeType.DSO, role=RoleType.ADMIN,
                                   dso_id=self.dso.id, is_active=True))
        await self.db.commit()
        timezone_check = patch.object(GhlCrm, "account_timezone", AsyncMock(return_value="America/New_York"))
        cache = patch.object(registration, "invalidate_dso_clinic_list_cache", AsyncMock())
        overview = patch.object(registration, "invalidate_dashboards", AsyncMock())
        for active in (timezone_check, cache, overview):
            active.start()
            self.addCleanup(active.stop)

    def clinic_form(self, name):
        return cliniccreate(crm_type="ghl", emr_type="opendental", clinic_name=name, clinic_number=len(name),
                            clinic_timezone="America/New_York", od_developer_key="d", od_customer_key="c",
                            crm_api_key="k", location_id="l", calendar_id="cal",
                            operatory_calendar_map={"Scheduled": [{"calendar_id": "cal", "operatories": [1]}]})

    async def test_a_new_dso_clinic_is_emailed_to_who_registered_it_and_the_dso_owner(self):
        kemi = await self.user("Kemi Bello", email="kemi@clinic.example")
        clinic = await registration.register_dso_clinic(self.db, dso=self.dso, payload=self.clinic_form("Harbour"),
                                                        actor_user_id=kemi.id)
        self.send.assert_not_awaited()
        self.ring.assert_awaited_once()
        await self.deliver()
        self.assertEqual(sorted(email.to for email in self.sent), ["kemi@clinic.example", "tola@clinic.example"])
        kemis = next(email for email in self.sent if email.to == "kemi@clinic.example")
        self.assertEqual(kemis.subject, "Harbour is set up on FumiSync")
        self.assertIn("Hi Kemi Bello, Harbour is now on FumiSync.", kemis.text)
        self.assertIn("runs OpenDental's API service", kemis.text)
        self.assertIn("to your GoHighLevel workflow", kemis.text)
        self.assertIn(f"Open settings: https://app.fumisync.test/clinic/{clinic.id}/settings", kemis.text)

    async def test_a_stand_alone_clinic_is_emailed_once_to_its_owner(self):
        await registration.register_standalone_clinic(self.db, payload=self.clinic_form("Lagoon"), owner_id=self.tola.id)
        await self.deliver()
        self.assertEqual([email.to for email in self.sent], ["tola@clinic.example"])

    async def clinic(self, name):
        return await registration.register_standalone_clinic(self.db, payload=self.clinic_form(name), owner_id=self.tola.id)

    async def test_an_invite_is_emailed_with_its_link_and_who_sent_it(self):
        harbour = await self.clinic("Harbour")
        invite = await invite_service.create_clinic_invite(self.db, clinic=harbour, email=" Ade@Gmail.com ", role="staff",
                                                           created_by=self.tola.id)
        await self.deliver()
        email = self.sent[-1]
        self.assertEqual((email.to, email.subject), ("ade@gmail.com", "Tola Ade invited you to join Harbour on FumiSync"))
        self.assertIn("Tola Ade (tola@clinic.example) invited you to join Harbour on FumiSync as Staff.", email.text)
        link = f"https://app.fumisync.test/accept-invite?token={invite['invite_token']}&email=ade%40gmail.com"
        self.assertIn(f"Accept invite: {link}", email.text)
        self.assertIn(f'href="{link}"', email.html.replace("&amp;", "&"))

    async def test_a_dso_invite_names_the_dso(self):
        actor = (await self.rows(RoleAssignment, user_id=self.tola.id))[0]
        await invite_service.create_dso_invite(self.db, dso_id=self.dso.id, actor=actor, email="ade@gmail.com",
                                               role="manager", created_by=self.tola.id)
        await self.deliver()
        self.assertEqual(self.sent[-1].subject, "Tola Ade invited you to join Bright Smiles on FumiSync")

    async def test_a_new_invite_replaces_the_email_of_the_old_one_and_only_for_the_same_team(self):
        harbour, lagoon = await self.clinic("Harbour"), await self.clinic("Lagoon")
        await self.deliver()  # the clinics' own emails
        self.sent.clear()
        await invite_service.create_clinic_invite(self.db, clinic=harbour, email="ade@gmail.com", role="staff",
                                                  created_by=self.tola.id)
        await invite_service.create_clinic_invite(self.db, clinic=lagoon, email="ade@gmail.com", role="staff",
                                                  created_by=self.tola.id)
        newest = await invite_service.create_clinic_invite(self.db, clinic=harbour, email="ade@gmail.com",
                                                           role="manager", created_by=self.tola.id)
        await self.deliver()
        self.assertEqual(sorted(email.subject for email in self.sent),
                         ["Tola Ade invited you to join Harbour on FumiSync",
                          "Tola Ade invited you to join Lagoon on FumiSync"])
        harbours = next(email for email in self.sent if "Harbour" in email.subject)
        self.assertIn(newest["invite_token"], harbours.text)  # the old invite's link no longer works


if __name__ == "__main__":
    unittest.main()
