"""The audit logs: what each DSO and each clinic sees of who did what.

The owner's decisions (2026-12-03):
- Each DSO and each clinic has its own log, read by its whole team (staff included).
- A DSO's log shows the DSO's own events (the DSO, its team, its wallet, KYC, funding) and,
  of its clinics, only who created a clinic, who switched one off, and money sent to a clinic
  and by whom. Everything else about a clinic is in that clinic's own log.
- A row shows who did it by name and email, or "FumiSync (automatic)" / "FumiSync support";
  never a user id. Rows are kept as written: nobody can change or delete one.
- Fresh start: rows saved before these logs existed are not shown.
- Pages go back in time with a cursor; pages are cached (older pages never change).

Bright Smiles is a DSO run by Tola (admin), with Bola on its staff. Its clinic Harbour has Kemi
as admin and Sade as staff. Femi owns Lagoon, a stand-alone clinic. ToroForge is faked.
"""
import inspect
import json
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from fastapi import HTTPException
from sqlalchemy import select

from test_clinic_team import ClinicTeamTestCase
from app.controllers import audit_log as audit_routes
from app.controllers.webhooks import webhook_config as webhook_routes
from app.models.entities import (
    Audit_logs, InboundEvent, RoleType, Users, Wallet, WalletStatus, WalletTransfer, WalletType,
)
from app.security.encryption import encrypt_secret
from app.services import audit_log_service, audit_logs, clinic_line, dso_clinic_page_service, invite_service, registration
from app.services.audit_logs import FUMISYNC, person, record_audit, record_event, support
from app.services.billing import funding_service as funding_module, wallet_service as wallet_module
from app.services.billing import wallet_transfer_service as transfer_module
from app.services.billing.funding_service import ToroForgeFundingService
from app.services.billing.wallet_service import ToroForgeWalletService
from app.services.billing.wallet_transfer_service import ToroForgeWalletTransferService
from app.services.errors import InvalidRequest

_guard = None


_quiet_ring = None


def setUpModule():
    global _guard, _quiet_ring
    _guard = guarded_local_services()
    _guard.__enter__()
    # New clinics and invites ring the email worker after saving their email; no worker here.
    _quiet_ring = patch("app.infrastructure.line_queue.ring_account_emails", AsyncMock())
    _quiet_ring.start()


def tearDownModule():
    _quiet_ring.stop()
    _guard.__exit__(None, None, None)


class AuditLogTestCase(ClinicTeamTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bola = await self.user("bola")
        await self.dso_role(self.bola, RoleType.STAFF)
        # No Redis here: a page is built every time; what was asked of the cache is kept.
        self.cache_calls = []

        async def build_now(scope, key, ttl_seconds, build):
            self.cache_calls.append((scope, key, ttl_seconds))
            return await build()
        for active in (patch.object(audit_log_service, "cached", build_now),
                       patch.object(registration, "invalidate_dso_clinic_list_cache", AsyncMock()),
                       patch.object(registration, "check_timezone_matches_crm", AsyncMock()),
                       patch.object(dso_clinic_page_service, "invalidate_dso_clinic_list_cache", AsyncMock()),
                       patch.object(invite_service, "_invalidate_team_cache", AsyncMock()),
                       patch.object(wallet_module, "invalidate_billing_scope", AsyncMock()),
                       patch.object(funding_module, "invalidate_billing_scope", AsyncMock()),
                       patch.object(transfer_module, "invalidate_billing_scope", AsyncMock())):
            active.start()
            self.addCleanup(active.stop)

    async def dso_log(self, user=None, **options) -> list[dict]:
        page = await audit_routes.get_dso_audit_log(self.dso.id, current_user=user or self.tola, db=self.db,
                                                    **{"category": None, "cursor": None, "limit": 50, **options})
        return [item.model_dump(mode="json") for item in page.items]

    async def clinic_log(self, clinic=None, user=None, **options) -> list[dict]:
        clinic = clinic or self.harbour
        reader = user or (self.femi if clinic.id == self.lagoon.id else self.kemi)
        page = await audit_routes.get_clinic_audit_log(clinic.id, current_user=reader, db=self.db,
                                                       **{"category": None, "cursor": None, "limit": 50, **options})
        return [item.model_dump(mode="json") for item in page.items]

    @staticmethod
    def lines(items) -> list[tuple]:
        """(who, what) for each row, oldest first, as a test reads most easily."""
        return [(item["who"], item["summary"]) for item in reversed(items)]


# ------------------------------------------------------------------ the row itself

class RowTests(AuditLogTestCase):
    async def test_a_row_names_who_did_it_by_name_and_email_and_never_by_id(self):
        record_event(self.db, by=person(self.tola), action="invite_sent", category="team",
                     summary="Invited ade@example.com as Staff", target="ade@example.com",
                     dso_id=self.dso.id, entity_type="invite", entity_id=uuid4())
        await self.db.commit()
        [row] = await self.dso_log()
        self.assertEqual((row["who"], row["who_email"], row["who_kind"], row["summary"], row["target"], row["result"]),
                         ("tola", "tola@clinic.example", "person", "Invited ade@example.com as Staff",
                          "ade@example.com", "success"))
        self.assertNotIn(str(self.tola.id), json.dumps(row))

    async def test_rows_done_by_fumisync_name_fumisync(self):
        record_event(self.db, by=FUMISYNC, action="kyc_verified", category="money", summary="KYC verified",
                     dso_id=self.dso.id, entity_type="wallet", entity_id=uuid4())
        record_event(self.db, by=support("Funmi"), action="changes_resent", category="support",
                     summary="Resent 2 failed changes to OpenDental", dso_id=self.dso.id,
                     entity_type="clinic", entity_id=uuid4())
        await self.db.commit()
        self.assertEqual([(row["who"], row["who_email"], row["who_kind"]) for row in await self.dso_log()],
                         [("FumiSync support", None, "support"), ("FumiSync (automatic)", None, "fumisync")])

    async def test_no_person_is_fumisync_and_a_person_whose_account_is_gone_is_a_removed_member(self):
        self.assertEqual(await audit_logs.person_by_id(self.db, None), FUMISYNC)
        self.assertEqual(await audit_logs.person_by_id(self.db, self.tola.id), person(self.tola))
        gone = await audit_logs.person_by_id(self.db, uuid4())
        self.assertEqual((gone.kind, gone.name, gone.email, gone.user_id), ("person", "A removed member", None, None))

    async def test_a_row_keeps_the_name_and_email_it_had_when_it_was_written(self):
        record_event(self.db, by=person(self.tola), action="dso_created", category="organization",
                     summary="Created the DSO Bright Smiles", dso_id=self.dso.id, entity_type="dso", entity_id=self.dso.id)
        await self.db.commit()
        self.tola.email = "tola@new.example"
        await self.db.commit()
        [row] = await self.dso_log()
        self.assertEqual(row["who_email"], "tola@clinic.example")

    async def test_rows_cannot_be_changed_or_deleted(self):
        row = record_event(self.db, by=person(self.tola), action="dso_created", category="organization",
                           summary="Created the DSO Bright Smiles", dso_id=self.dso.id, entity_type="dso",
                           entity_id=self.dso.id)
        await self.db.commit()
        row.summary = "Something else"
        with self.assertRaises(audit_logs.AuditRowsAreFinal):
            await self.db.commit()
        await self.db.rollback()
        await self.db.delete(row)
        with self.assertRaises(audit_logs.AuditRowsAreFinal):
            await self.db.commit()

    async def test_a_row_must_belong_to_a_log(self):
        with self.assertRaises(ValueError):
            record_event(self.db, by=FUMISYNC, action="x", category="support", summary="x", entity_type="x", entity_id=None)

    async def test_a_row_says_what_kind_of_thing_and_how_it_went_in_words_the_page_knows(self):
        # A category or result the page does not know would fail the whole page, not just the row.
        for wrong in ({"category": "billing"}, {"status": "uncertain"}):
            with self.subTest(**wrong), self.assertRaises(ValueError):
                record_event(self.db, by=FUMISYNC, action="x", summary="x", entity_type="x", entity_id=None,
                             clinic_id=self.harbour.id, **{"category": "support", **wrong})

    async def test_rows_from_before_the_logs_existed_are_not_shown(self):
        record_audit(self.db, clinic_id=self.harbour.id, entity_type="clinic", entity_id=self.harbour.id, action="disable")
        await self.db.commit()
        self.assertEqual(await self.clinic_log(), [])


# ------------------------------------------------------------------ who reads

class WhoReadsTests(AuditLogTestCase):
    async def test_the_whole_team_reads_its_log(self):
        for user in (self.tola, self.bola):  # the DSO's admin and its staff
            await self.dso_log(user)
        for user in (self.kemi, self.sade):  # Harbour's admin and its staff
            await self.clinic_log(user=user)
        await self.clinic_log(self.lagoon, user=self.femi)

    async def test_nobody_else_reads_it(self):
        refusals = [(self.dso_log, self.kemi),                  # a DSO clinic's admin has no DSO role
                    (self.dso_log, self.femi),                  # a stranger
                    (self.clinic_log, self.tola),               # a DSO role opens no DSO clinic
                    (self.clinic_log, self.femi)]
        for read, user in refusals:
            with self.subTest(read=read.__name__, user=user.full_name), self.assertRaises(HTTPException) as refused:
                await read(user=user)
            self.assertEqual(refused.exception.status_code, 403)


# ------------------------------------------------------------------ pages and cache

class PagesTests(AuditLogTestCase):
    async def write(self, count, category="team"):
        for number in range(count):
            record_event(self.db, by=person(self.kemi), action="invite_sent", category=category,
                         summary=f"Invited person{number}@example.com as Staff", clinic_id=self.harbour.id,
                         entity_type="invite", entity_id=uuid4())
            await self.db.commit()

    async def test_pages_go_back_in_time_without_gaps_or_repeats(self):
        await self.write(7)
        summaries, cursor, pages = [], None, 0
        while True:
            page = await audit_routes.get_clinic_audit_log(self.harbour.id, category=None, cursor=cursor, limit=3,
                                                           current_user=self.kemi, db=self.db)
            summaries += [item.summary for item in page.items]
            pages, cursor = pages + 1, page.next_cursor
            if cursor is None:
                break
        self.assertEqual(pages, 3)
        self.assertEqual(summaries, [f"Invited person{number}@example.com as Staff" for number in range(6, -1, -1)])

    async def test_rows_written_at_the_same_moment_are_paged_by_id_without_gaps_or_repeats(self):
        moment = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
        for number in range(5):
            row = record_event(self.db, by=person(self.kemi), action="invite_sent", category="team",
                               summary=f"Invited person{number}@example.com as Staff", clinic_id=self.harbour.id,
                               entity_type="invite", entity_id=uuid4())
            row.created_at = moment  # before it is saved: the same microsecond for all five
        await self.db.commit()
        ids, cursor = [], None
        while True:
            page = await audit_routes.get_clinic_audit_log(self.harbour.id, category=None, cursor=cursor, limit=2,
                                                           current_user=self.kemi, db=self.db)
            ids += [item.id for item in page.items]
            cursor = page.next_cursor
            if cursor is None:
                break
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(len(set(ids)), 5)

    async def test_a_category_shows_only_its_rows(self):
        await self.write(2, category="team")
        await self.write(1, category="settings")
        self.assertEqual(len(await self.clinic_log(category="settings")), 1)
        self.assertEqual(len(await self.clinic_log(category="team")), 2)

    async def test_a_cursor_that_was_not_given_by_us_is_refused(self):
        with self.assertRaises(InvalidRequest):
            await self.clinic_log(cursor="not-a-cursor")

    async def test_the_first_page_is_cached_briefly_and_older_pages_for_long(self):
        await self.write(3)
        first = await audit_routes.get_clinic_audit_log(self.harbour.id, category=None, cursor=None, limit=2,
                                                        current_user=self.kemi, db=self.db)
        await audit_routes.get_clinic_audit_log(self.harbour.id, category=None, cursor=first.next_cursor, limit=2,
                                                current_user=self.kemi, db=self.db)
        (first_scope, first_key, first_ttl), (older_scope, older_key, older_ttl) = self.cache_calls
        self.assertEqual({first_scope, older_scope}, {f"audit_log:clinic:{self.harbour.id}"})
        self.assertNotEqual(first_key, older_key)
        self.assertLess(first_ttl, older_ttl)

    async def test_a_saved_row_drops_its_logs_cached_pages_and_a_rolled_back_one_none(self):
        from app.infrastructure.database import AppSession
        db = AppSession(bind=self.engine, expire_on_commit=False, autoflush=False)
        try:
            def disable():
                record_event(db, by=person(self.tola), action="clinic_disabled", category="organization",
                             summary="Switched off the clinic Harbour", clinic_id=self.harbour.id, dso_id=self.dso.id,
                             entity_type="clinic", entity_id=self.harbour.id)
            with patch("app.infrastructure.cache.versioned.invalidate", AsyncMock()) as invalidate:
                disable()
                invalidate.assert_not_awaited()  # not before it is saved
                await db.commit()
                invalidate.assert_awaited_once_with(f"audit_log:clinic:{self.harbour.id}", f"audit_log:dso:{self.dso.id}")
                await db.commit()  # once: the note is used up
                disable()
                await db.rollback()  # never saved: nothing changed
                await db.commit()
            invalidate.assert_awaited_once()
        finally:
            await db.close()

    def test_the_app_the_worker_and_the_tools_all_use_that_session(self):
        from app.infrastructure import database
        self.assertIs(database.AsyncSessionLocal.class_, database.AppSession)  # requests and tools
        self.assertIn("class_=AppSession", inspect.getsource(database.worker_session))  # each job


# ------------------------------------------------------------------ what each log shows

class OrganizationEventsTests(AuditLogTestCase):
    async def test_a_new_dso(self):
        ade = await self.user("ade")
        dso = await registration.create_dso(self.db, user_id=ade.id, name="Ade Dental Group")
        page = await audit_routes.get_dso_audit_log(dso.id, category=None, cursor=None, limit=50,
                                                    current_user=ade, db=self.db)
        self.assertEqual(self.lines([item.model_dump() for item in page.items]),
                         [("ade", "Created the DSO Ade Dental Group")])

    async def test_a_clinic_created_in_the_dso_is_in_both_logs(self):
        from test_phase_5_services import clinic_payload
        clinic = await registration.register_dso_clinic(self.db, dso=self.dso, payload=clinic_payload(clinic_name="Marina"),
                                                        actor_user_id=self.tola.id)
        self.assertEqual(self.lines(await self.dso_log()), [("tola", "Created the clinic Marina")])
        self.assertEqual(self.lines(await self.clinic_log(clinic, user=self.tola)), [("tola", "Created the clinic Marina")])

    async def test_a_standalone_clinic_is_in_its_own_log(self):
        from test_phase_5_services import clinic_payload
        ade = await self.user("ade")
        clinic = await registration.register_standalone_clinic(self.db, payload=clinic_payload(clinic_name="Ade Smiles"),
                                                               owner_id=ade.id)
        self.assertEqual(self.lines(await self.clinic_log(clinic, user=ade)), [("ade", "Registered the clinic Ade Smiles")])

    async def test_switching_a_clinic_off_is_in_both_logs(self):
        await dso_clinic_page_service.disable_dso_clinic(self.db, dso_id=self.dso.id, clinic_id=self.harbour.id,
                                                         disabled_by=self.tola.id)
        self.assertEqual(self.lines(await self.dso_log()), [("tola", "Switched off the clinic Harbour")])
        self.assertEqual(self.lines(await self.clinic_log()), [("tola", "Switched off the clinic Harbour")])


def naive_utc_now():
    # SQLite drops tzinfo when reading timestamps back; PostgreSQL keeps it (as test_phase_5_services).
    return datetime.now(timezone.utc).replace(tzinfo=None)


@patch.object(invite_service, "_now", naive_utc_now)
class TeamEventsTests(AuditLogTestCase):
    async def test_dso_invites_are_in_the_dso_log(self):
        tola_role = await self.dso_role_of(self.tola)
        await invite_service.create_dso_invite(self.db, dso_id=self.dso.id, actor=tola_role, email="ade@example.com",
                                               role="manager", created_by=self.tola.id)
        await invite_service.create_dso_invite(self.db, dso_id=self.dso.id, actor=tola_role, email="ade@example.com",
                                               role="manager", created_by=self.tola.id)
        self.assertEqual(self.lines(await self.dso_log()),
                         [("tola", "Invited ade@example.com as Manager"),
                          ("tola", "Sent a new invite to ade@example.com as Manager; the earlier one no longer works")])

    async def test_clinic_invites_and_joining_are_in_the_clinic_log_only(self):
        answer = await invite_service.create_clinic_invite(self.db, clinic=self.harbour, email="ade@example.com",
                                                           role="staff", created_by=self.kemi.id)
        ade = await self.user("ade")
        ade.email = "ade@example.com"
        await self.db.commit()
        await invite_service.accept_invite(self.db, token=answer["invite_token"], user=ade)
        self.assertEqual(self.lines(await self.clinic_log()),
                         [("kemi", "Invited ade@example.com as Staff"), ("ade", "Accepted the invite and joined as Staff")])
        self.assertEqual(await self.dso_log(), [])  # clinic-internal: not the DSO's

    async def dso_role_of(self, user):
        from app.models.entities import RoleAssignment
        return await self.db.scalar(select(RoleAssignment).where(RoleAssignment.user_id == user.id,
                                                                 RoleAssignment.dso_id == self.dso.id))


class SettingsAndSupportEventsTests(AuditLogTestCase):
    async def test_seeing_the_webhook_secret_is_in_the_clinic_log(self):
        self.harbour.connection("crm").webhook_secret = encrypt_secret("secret")
        await self.db.commit()
        await webhook_routes.get_clinic_webhook_config(self.harbour.id, current_user=self.kemi, db=self.db)
        self.assertEqual(self.lines(await self.clinic_log()), [("kemi", "Viewed the webhook secret")])
        self.assertEqual(await self.dso_log(), [])

    async def test_our_support_work_is_in_the_clinic_log_as_fumisync_support(self):
        with patch.object(clinic_line.line_queue, "wake_clinic", AsyncMock()), \
             patch.object(clinic_line, "_clinic_list_changed", AsyncMock()):
            await clinic_line.resume_after_new_keys(self.db, self.harbour.id, by=support("Funmi"))
        [row] = await self.clinic_log()
        self.assertEqual((row["who"], row["summary"], row["category"]),
                         ("FumiSync support", "Restarted syncing after new OpenDental keys", "support"))
        self.assertEqual(await self.dso_log(), [])


# ------------------------------------------------------------------ money

class MoneyTestCase(AuditLogTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.treasury = Wallet(id=uuid4(), dso_id=self.dso.id, wallet_type=WalletType.DSO_TREASURY,
                               status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=100000,
                               external_wallet_address="0xtreasury", kyc_verified=True,
                               external_wallet_password_encrypted=encrypt_secret("password"))
        self.harbour_wallet = Wallet(id=uuid4(), clinic_id=self.harbour.id, dso_id=self.dso.id,
                                     wallet_type=WalletType.CLINIC, status=WalletStatus.ACTIVE, currency="USD",
                                     cached_balance_minor=0, external_wallet_address="0xharbour", kyc_verified=True)
        self.lagoon_wallet = Wallet(id=uuid4(), clinic_id=self.lagoon.id, wallet_type=WalletType.CLINIC,
                                    status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0,
                                    external_wallet_address="0xlagoon", kyc_verified=True)
        self.db.add_all([self.treasury, self.harbour_wallet, self.lagoon_wallet])
        await self.db.commit()


class TransferEventsTests(MoneyTestCase):
    def transfers(self, **answer):
        client = SimpleNamespace(make_inter_wallet_transfer=AsyncMock(
            return_value={"result": True, "data": [{"TX_ID": "TRANSFER1"}]}, **answer))
        return ToroForgeWalletTransferService(self.db, client)

    async def send(self, service, key="pay-1"):
        return await service.transfer_from_dso_to_clinic(dso_id=self.dso.id, clinic_id=self.harbour.id, amount="250",
                                                         currency="USD", idempotency_key=key,
                                                         initiated_by_user_id=self.tola.id)

    async def test_money_sent_to_a_clinic_is_sending_then_reached_in_the_dsos_log(self):
        # "Sending" is written before ToroForge is asked; "reached" once it confirms (owner, 2026-12-09).
        await self.send(self.transfers())
        self.assertEqual(self.lines(await self.dso_log()), [("tola", "Sending 250.00 USD to Harbour"),
                                                            ("FumiSync (automatic)", "250.00 USD reached Harbour")])
        self.assertEqual(await self.clinic_log(), [])  # the clinic's wallet ledger has it already

    async def test_a_transfer_that_failed_says_so(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError
        with self.assertRaises(ToroForgeNotReachedError):
            await self.send(self.transfers(side_effect=ToroForgeNotReachedError("down")))
        rows = await self.dso_log()
        self.assertEqual([(row["summary"], row["result"]) for row in reversed(rows)],
                         [("Sending 250.00 USD to Harbour", "success"),
                          ("Sending 250.00 USD to Harbour failed: ToroForge could not be reached; nothing was sent",
                           "failed")])
        self.assertEqual(await self.clinic_log(), [])


class FundingEventsTests(MoneyTestCase):
    def funding(self, address="0xlagoon", balance="10", **answer):
        client = SimpleNamespace(
            initialize_payment=AsyncMock(return_value={"result": True, "txid": "TX1"}, **answer),
            get_address_balance=AsyncMock(return_value={"result": True, "bal_dollar": balance}),
            # As ToroForge really answers (test_toroforge_replies): result false, the paid record in it.
            get_payment_by_txid=AsyncMock(return_value={"result": False, "data": [
                {"TX_ID": "TX1", "TX_Currency": "usd", "TX_Address": address, "TX_AmountToken": 10,
                 "TX_StatusID": 1, "TX_Approved": 1, "TX_PaidAmount": 1}]}),
            client=SimpleNamespace(config=SimpleNamespace(admin="test", adminpwd="test")))
        return ToroForgeFundingService(self.db, client)

    async def start(self, service, wallet, user):
        return await service.initialize_wallet_funding(
            wallet_id=wallet.id, request_id="fund-1", amount="10", currency="USD", payment_type="card",
            success_url="https://example.com/ok", cancel_url="https://example.com/no", started_by=person(user))

    async def fund(self, wallet, user, address):
        # ToroForge's balance shows what the wallet had plus the 10.00 USD deposit.
        service = self.funding(address, balance=f"{wallet.cached_balance_minor / 100 + 10:.2f}")
        started = await self.start(service, wallet, user)
        await service.verify_wallet_deposit(wallet_id=wallet.id,
                                            payment_transaction_id=UUID(started["payment_transaction_id"]), txid="TX1",
                                            checked_by=person(user))

    async def test_the_dso_funding_its_wallet_is_in_the_dso_log(self):
        await self.fund(self.treasury, self.tola, "0xtreasury")
        rows = await self.dso_log()
        self.assertEqual(self.lines(rows), [("tola", "Started adding 10.00 USD to the DSO's wallet"),
                                            ("tola", "10.00 USD added to the DSO's wallet")])
        self.assertEqual([row["action"] for row in reversed(rows)], ["funding_started", "funding_succeeded"])

    async def test_a_standalone_clinic_funding_its_wallet_is_in_its_log(self):
        await self.fund(self.lagoon_wallet, self.femi, "0xlagoon")
        self.assertEqual(self.lines(await self.clinic_log(self.lagoon)),
                         [("femi", "Started adding 10.00 USD to Lagoon's wallet"),
                          ("femi", "10.00 USD added to Lagoon's wallet")])
        self.assertEqual(await self.dso_log(), [])

    def test_money_for_a_dso_clinics_wallet_is_the_dsos_never_the_clinics(self):
        # A DSO clinic's wallet is never funded directly (wallet_access); if money ever moves
        # through it outside a transfer, the DSO runs that money and its log shows it.
        self.assertEqual(audit_logs.money_log(self.harbour_wallet), {"dso_id": self.dso.id})
        self.assertEqual(audit_logs.money_log(self.treasury), {"dso_id": self.dso.id})
        self.assertEqual(audit_logs.money_log(self.lagoon_wallet), {"clinic_id": self.lagoon.id})

    async def test_funding_that_could_not_start_says_so(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError
        with self.assertRaises(ToroForgeNotReachedError):
            await self.start(self.funding(side_effect=ToroForgeNotReachedError("down")), self.lagoon_wallet, self.femi)
        [row] = await self.clinic_log(self.lagoon)
        self.assertEqual(row["action"], "funding_failed")
        self.assertEqual((row["summary"], row["result"]),
                         ("Could not start adding 10.00 USD to Lagoon's wallet: "
                          "ToroForge could not be reached; nothing was started", "failed"))


class WalletEventsTests(AuditLogTestCase):
    async def test_a_new_wallet_is_in_its_owners_log(self):
        keys = SimpleNamespace(create_keystore=AsyncMock(return_value="0xnew"), verify_key=AsyncMock(return_value=True))
        names = SimpleNamespace(assert_name_available=AsyncMock(), set_name=AsyncMock(),
                                get_address_for_name=AsyncMock(return_value="0xnew"))
        wallets = ToroForgeWalletService(self.db, keys, names)
        await wallets.create_and_provision_dso_wallet(dso_id=self.dso.id, username="brightsmiles",
                                                      idempotency_key="wallet-1", initiated_by_user_id=self.tola.id)
        self.assertEqual(self.lines(await self.dso_log()), [("tola", "Created the wallet brightsmiles")])

    async def test_a_dso_clinics_wallet_is_in_the_clinic_log_only(self):
        keys = SimpleNamespace(create_keystore=AsyncMock(return_value="0xnew"), verify_key=AsyncMock(return_value=True))
        names = SimpleNamespace(assert_name_available=AsyncMock(), set_name=AsyncMock(),
                                get_address_for_name=AsyncMock(return_value="0xnew"))
        wallets = ToroForgeWalletService(self.db, keys, names)
        await wallets.create_and_provision_clinic_wallet(clinic_id=self.harbour.id, username="harbour",
                                                         idempotency_key="wallet-2", initiated_by_user_id=self.kemi.id)
        self.assertEqual(self.lines(await self.clinic_log()), [("kemi", "Created the wallet harbour")])

    async def test_whoever_creates_the_clinics_wallet_is_named_a_manager_too(self):
        ola = await self.user("ola")
        await self.role(ola, self.harbour, RoleType.MANAGER)
        keys = SimpleNamespace(create_keystore=AsyncMock(return_value="0xnew"), verify_key=AsyncMock(return_value=True))
        names = SimpleNamespace(assert_name_available=AsyncMock(), set_name=AsyncMock(),
                                get_address_for_name=AsyncMock(return_value="0xnew"))
        wallets = ToroForgeWalletService(self.db, keys, names)
        await wallets.create_and_provision_clinic_wallet(clinic_id=self.harbour.id, username="harbour",
                                                         idempotency_key="wallet-3", initiated_by_user_id=ola.id)
        self.assertEqual(self.lines(await self.clinic_log()), [("ola", "Created the wallet harbour")])
        self.assertEqual(await self.dso_log(), [])


if __name__ == "__main__":
    unittest.main()
