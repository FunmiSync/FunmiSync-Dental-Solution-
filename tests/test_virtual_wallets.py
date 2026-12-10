"""Wallets are FumiSync's own (owner, 2026-12-10).

A wallet is a name, an address and a balance in FumiSync's ledger: issued at once, with no
ToroForge wallet, no KYC and no password. Its address (FSW-XXXX-XXXX-XXXX, domain.wallet_address)
is unique; its name need not be. A DSO sends money to one of its clinics, by the clinic and its
wallet's address, as a move in the ledger, done the moment it is saved. Every top-up is
paid into FumiSync's own project wallet, and once a day the worker checks that wallet still holds
every balance together.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import func, select

from local_database import close_local_session, local_session
from app.infrastructure.providers.toroforge.exceptions import ToroForgeTimeoutError, ToroForgeValidationError
from app.models.entities import (
    Audit_logs, Dso, LedgerDirection, LedgerEntryType, LedgerStatus, RegisteredClinics, RoleAssignment, RoleType,
    ScopeType, UserNotification, Users, Wallet, WalletLedgerEntry, WalletStatus, WalletTransfer, WalletTransferStatus,
    WalletType,
)
from app.services.billing import project_wallet
from app.domain.wallet_address import new_address, normalize_address
from app.services.billing.wallet_service import MAX_NAME, WalletService
from app.services.billing.wallet_transfer_service import WalletTransferService
from app.services.errors import Conflict, InvalidRequest, NotFound
from clinic_rows import connections

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


def clinic_row(name, dso_id=None):
    return RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=1, clinic_timezone="UTC",
                             integrations=connections(), owner_id=uuid4(), dso_id=dso_id)


class WalletTestCase(unittest.IsolatedAsyncioTestCase):
    """Bright Smiles, a DSO run by Tola, with Bisi as a manager; Harbour is one of its clinics, with
    Kemi on its team. Lagoon is a clinic on its own."""

    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        for module in ("wallet_service", "wallet_transfer_service"):
            cache = patch(f"app.services.billing.{module}.invalidate_billing_scope", AsyncMock())
            cache.start()
            self.addCleanup(cache.stop)
        self.tola = Users(id=uuid4(), full_name="Tola", email="tola@dso.example", password="unused")
        self.bisi = Users(id=uuid4(), full_name="Bisi", email="bisi@dso.example", password="unused")
        self.kemi = Users(id=uuid4(), full_name="Kemi", email="kemi@clinic.example", password="unused")
        dso = Dso(id=uuid4(), name="Bright Smiles", user_id=self.tola.id)
        self.dso_id = dso.id
        self.harbour = clinic_row("Harbour", dso_id=dso.id)
        self.lagoon = clinic_row("Lagoon")
        self.db.add_all([self.tola, self.bisi, self.kemi, dso, self.harbour, self.lagoon])
        self.db.add_all([
            RoleAssignment(id=uuid4(), user_id=self.tola.id, scope_type=ScopeType.DSO, role=RoleType.ADMIN, dso_id=dso.id),
            RoleAssignment(id=uuid4(), user_id=self.bisi.id, scope_type=ScopeType.DSO, role=RoleType.MANAGER,
                           dso_id=dso.id),
            RoleAssignment(id=uuid4(), user_id=self.kemi.id, scope_type=ScopeType.CLINIC, role=RoleType.ADMIN,
                           clinic_id=self.harbour.id, is_active=True),
        ])
        await self.db.commit()
        self.wallets = WalletService(self.db)

    async def wallet_count(self):
        return await self.db.scalar(select(func.count()).select_from(Wallet))

    async def audit(self):
        return [(row.action, row.summary) for row in (await self.db.scalars(select(Audit_logs))).all()]


class OpeningAWalletTests(WalletTestCase):
    async def test_a_clinic_gets_an_active_wallet_at_once_named_as_asked(self):
        opened = await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name="  Lagoon   Dental ",
                                                       by_user_id=self.kemi.id)
        wallet = opened.wallet
        self.assertTrue(opened.created)
        self.assertEqual((wallet.name, wallet.status, wallet.currency, wallet.cached_balance_minor, wallet.wallet_type),
                         ("Lagoon Dental", WalletStatus.ACTIVE, "USD", 0, WalletType.CLINIC))
        self.assertEqual((wallet.clinic_id, wallet.dso_id), (self.lagoon.id, None))
        self.assertEqual(normalize_address(wallet.address), wallet.address)  # FSW-XXXX-XXXX-XXXX
        self.assertEqual(await self.audit(), [("wallet_created", "Created the wallet Lagoon Dental")])

    async def test_a_dso_gets_its_treasury(self):
        opened = await self.wallets.open_dso_wallet(dso_id=self.dso_id, name="Bright Smiles", by_user_id=self.tola.id)
        self.assertEqual((opened.created, opened.wallet.wallet_type, opened.wallet.dso_id, opened.wallet.clinic_id),
                         (True, WalletType.DSO_TREASURY, self.dso_id, None))

    async def test_a_dso_clinic_wallet_carries_its_dso(self):
        opened = await self.wallets.open_clinic_wallet(clinic_id=self.harbour.id, name="Harbour", by_user_id=self.bisi.id)
        self.assertEqual((opened.wallet.clinic_id, opened.wallet.dso_id), (self.harbour.id, self.dso_id))

    async def test_asking_again_answers_with_the_wallet_already_there(self):
        """A retry after a lost answer, or a second tab: never a second wallet, never an error."""
        first = await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name="Lagoon", by_user_id=self.kemi.id)
        again = await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name="Something else",
                                                      by_user_id=self.kemi.id)
        self.assertEqual((again.created, again.wallet.id, again.wallet.name), (False, first.wallet.id, "Lagoon"))
        self.assertEqual(await self.wallet_count(), 1)
        self.assertEqual(len(await self.audit()), 1)

    async def test_wallets_may_share_a_name_and_their_addresses_tell_them_apart(self):
        """Names need not be unique (owner, 2026-12-10): the address is what a transfer goes to."""
        treasury = await self.wallets.open_dso_wallet(dso_id=self.dso_id, name="Smiles", by_user_id=self.tola.id)
        clinic = await self.wallets.open_clinic_wallet(clinic_id=self.harbour.id, name="  SMILES ",
                                                       by_user_id=self.bisi.id)
        lagoon = await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name="Smiles", by_user_id=self.kemi.id)
        self.assertEqual([opened.created for opened in (treasury, clinic, lagoon)], [True, True, True])
        self.assertEqual(clinic.wallet.name, "SMILES")
        self.assertEqual(len({opened.wallet.address for opened in (treasury, clinic, lagoon)}), 3)

    async def test_an_address_another_wallet_has_is_never_given_twice(self):
        """Two wallets drawing the same address is about one chance in tens of quadrillions; the
        database's unique index refuses the second, and it draws again."""
        first = await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name="Lagoon", by_user_id=self.kemi.id)
        fresh = new_address()
        with patch("app.services.billing.wallet_service.new_address", side_effect=[first.wallet.address, fresh]):
            second = await self.wallets.open_clinic_wallet(clinic_id=self.harbour.id, name="Harbour",
                                                           by_user_id=self.bisi.id)
        self.assertEqual((second.created, second.wallet.address), (True, fresh))
        self.assertEqual(await self.wallet_count(), 2)
        self.assertEqual([action for action, _ in await self.audit()], ["wallet_created", "wallet_created"])

    async def test_the_same_clinic_saved_first_by_another_request_answers_with_that_wallet(self):
        """A retry racing the first request: its look finds nothing, then its save meets the
        wallet the first one saved, and it answers with that one."""
        earlier = Wallet(id=uuid4(), clinic_id=self.lagoon.id, wallet_type=WalletType.CLINIC, name="Lagoon",
                         address=new_address(), status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0)
        self.db.add(earlier)
        await self.db.commit()
        real_scalar, looked = self.db.scalar, []

        async def first_look_misses(statement, *args, **kwargs):
            if not looked:
                looked.append(statement)
                return None
            return await real_scalar(statement, *args, **kwargs)
        with patch.object(self.db, "scalar", first_look_misses):
            opened = await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name="Lagoon two",
                                                           by_user_id=self.kemi.id)
        self.assertEqual((opened.created, opened.wallet.id), (False, earlier.id))
        self.assertEqual(await self.wallet_count(), 1)

    async def test_names_that_cannot_be_used(self):
        for name, why in (("", "Give the wallet a name."), ("   ", "Give the wallet a name."),
                          ("x" * (MAX_NAME + 1), f"A wallet's name can be at most {MAX_NAME} characters."),
                          ("Bad\x00name", "A wallet's name can only have letters, numbers, spaces and punctuation.")):
            with self.subTest(name=name), self.assertRaises(InvalidRequest) as refused:
                await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name=name, by_user_id=self.kemi.id)
            self.assertEqual(refused.exception.detail, why)
        self.assertEqual(await self.wallet_count(), 0)

    async def test_the_longest_name_allowed_is_kept(self):
        opened = await self.wallets.open_clinic_wallet(clinic_id=self.lagoon.id, name="x" * MAX_NAME,
                                                       by_user_id=self.kemi.id)
        self.assertEqual(len(opened.wallet.name), MAX_NAME)

    async def test_a_clinic_or_dso_that_does_not_exist(self):
        with self.assertRaises(NotFound):
            await self.wallets.open_clinic_wallet(clinic_id=uuid4(), name="Ghost", by_user_id=self.kemi.id)
        with self.assertRaises(NotFound):
            await self.wallets.open_dso_wallet(dso_id=uuid4(), name="Ghost", by_user_id=self.tola.id)


class TransferTestCase(WalletTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.treasury = Wallet(id=uuid4(), dso_id=self.dso_id, wallet_type=WalletType.DSO_TREASURY, name="Bright Smiles",
                               address=new_address(), status=WalletStatus.ACTIVE, currency="USD",
                               cached_balance_minor=10000)
        self.clinic_wallet = Wallet(id=uuid4(), clinic_id=self.harbour.id, dso_id=self.dso_id,
                                    wallet_type=WalletType.CLINIC, name="Harbour", address=new_address(),
                                    status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=500)
        self.db.add_all([self.treasury, self.clinic_wallet])
        await self.db.commit()
        # Plain copies: a refused transfer rolls back, which expires every row the session holds.
        self.harbour_id, self.harbour_address = self.harbour.id, self.clinic_wallet.address
        self.treasury_address, self.bisi_id = self.treasury.address, self.bisi.id
        self.transfers = WalletTransferService(self.db)

    async def send(self, amount="25", key="first", clinic_id=None, to_address=None):
        return await self.transfers.transfer_from_dso_to_clinic(
            dso_id=self.dso_id, clinic_id=clinic_id or self.harbour_id,
            to_address=to_address or self.harbour_address, amount=amount, currency="USD",
            idempotency_key=key, initiated_by_user_id=self.bisi_id)

    async def balances(self):
        await self.db.refresh(self.treasury)
        await self.db.refresh(self.clinic_wallet)
        return self.treasury.cached_balance_minor, self.clinic_wallet.cached_balance_minor

    async def ledger(self):
        rows = (await self.db.scalars(select(WalletLedgerEntry).order_by(WalletLedgerEntry.direction))).all()
        return [(row.wallet_id, row.entry_type, row.direction, row.status, row.amount_minor, row.balance_after_minor)
                for row in rows]

    async def bell(self):
        return [(row.user_id, row.message) for row in (await self.db.scalars(select(UserNotification))).all()]


class SendingToAClinicTests(TransferTestCase):
    async def test_the_money_moves_at_once_in_the_ledger(self):
        answer = await self.send()
        self.assertEqual((answer["status"], answer["amount_minor"], answer["reused"]), ("completed", 2500, False))
        self.assertEqual((answer["sender_new_cached_balance_minor"], answer["receiver_new_cached_balance_minor"]),
                         (7500, 3000))
        self.assertEqual(await self.balances(), (7500, 3000))
        self.assertEqual(await self.ledger(), [
            (self.clinic_wallet.id, LedgerEntryType.TRANSFER_IN, LedgerDirection.CREDIT, LedgerStatus.POSTED, 2500, 3000),
            (self.treasury.id, LedgerEntryType.TRANSFER_OUT, LedgerDirection.DEBIT, LedgerStatus.POSTED, 2500, 7500),
        ])
        transfer = await self.db.get(WalletTransfer, UUID(answer["wallet_transfer_id"]))
        self.assertEqual((transfer.status, transfer.completed_at is not None), (WalletTransferStatus.COMPLETED, True))

    async def test_the_clinics_team_is_told_and_the_dsos_log_has_it(self):
        await self.send()
        self.assertEqual(await self.bell(), [(self.kemi.id, "Your DSO (Bisi) sent $25.00 to Harbour's wallet.")])
        self.assertEqual(await self.audit(), [("transfer_completed", "Sent 25.00 USD to Harbour")])

    async def test_the_same_key_again_answers_with_the_transfer_already_made(self):
        first = await self.send(key="once")
        again = await self.send(key="once")
        self.assertEqual((again["wallet_transfer_id"], again["reused"]), (first["wallet_transfer_id"], True))
        self.assertEqual(await self.balances(), (7500, 3000))
        self.assertEqual(len(await self.bell()), 1)

    async def test_the_same_key_for_another_amount_is_refused(self):
        await self.send(key="once")
        with self.assertRaises(ToroForgeValidationError) as refused:
            await self.send(amount="30", key="once")
        self.assertEqual(str(refused.exception), "Idempotency key conflicts with an existing transfer")
        self.assertEqual(await self.balances(), (7500, 3000))

    async def test_more_than_the_treasury_holds_is_refused_and_nothing_moves(self):
        with self.assertRaises(ToroForgeValidationError) as refused:
            await self.send(amount="100.01")
        self.assertEqual(str(refused.exception), "DSO treasury wallet has insufficient balance")
        self.assertEqual(await self.balances(), (10000, 500))
        self.assertEqual((await self.ledger(), await self.bell()), ([], []))

    async def test_the_whole_balance_can_be_sent(self):
        await self.send(amount="100")
        self.assertEqual(await self.balances(), (0, 10500))

    async def test_the_address_may_be_typed_any_way(self):
        typed = self.harbour_address.replace("-", "").lower()
        await self.send(to_address=typed)
        self.assertEqual(await self.balances(), (7500, 3000))

    async def test_an_address_that_is_not_the_clinics_wallet_is_refused_and_nothing_moves(self):
        """The clinic chosen and the address must agree (owner, 2026-12-10): the DSO's own treasury,
        or a wallet outside the DSO, is never paid by mistake."""
        lagoon_wallet = Wallet(id=uuid4(), clinic_id=self.lagoon.id, wallet_type=WalletType.CLINIC, name="Harbour",
                               address=new_address(), status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0)
        self.db.add(lagoon_wallet)
        await self.db.commit()
        for other in (self.treasury_address, lagoon_wallet.address, new_address()):
            with self.subTest(address=other), self.assertRaises(ToroForgeValidationError) as refused:
                await self.send(to_address=other)
            self.assertEqual(str(refused.exception), "That address is not Harbour's wallet")
        self.assertEqual(await self.balances(), (10000, 500))
        self.assertEqual((await self.ledger(), await self.bell()), ([], []))

    async def test_a_mistyped_address_is_refused_before_anything_is_looked_up(self):
        address = self.harbour_address
        typo = address[:-1] + ("0" if address[-1] != "0" else "1")
        for bad in (typo, "0x" + "ab" * 20, "Harbour", ""):
            with self.subTest(address=bad), self.assertRaises(ToroForgeValidationError) as refused:
                await self.transfers.transfer_from_dso_to_clinic(
                    dso_id=self.dso_id, clinic_id=self.harbour_id, to_address=bad, amount="25", currency="USD",
                    idempotency_key="typo", initiated_by_user_id=self.bisi_id)
            self.assertEqual(str(refused.exception), "That isn't a FumiSync wallet address. Check it for typos.")
        self.assertEqual(await self.balances(), (10000, 500))

    async def test_a_clinic_of_another_dso_is_refused(self):
        with self.assertRaises(ToroForgeValidationError) as refused:
            await self.send(clinic_id=self.lagoon.id)
        self.assertEqual(str(refused.exception), "Clinic does not belong to this DSO")

    async def test_a_clinic_with_no_wallet_yet_is_refused(self):
        await self.db.delete(self.clinic_wallet)
        await self.db.commit()
        with self.assertRaises(ToroForgeValidationError) as refused:
            await self.send()
        self.assertEqual(str(refused.exception), "Clinic wallet not found")
        await self.db.refresh(self.treasury)
        self.assertEqual(self.treasury.cached_balance_minor, 10000)

    async def test_a_wallet_switched_off_is_refused(self):
        self.clinic_wallet.status = WalletStatus.DISABLED
        await self.db.commit()
        with self.assertRaises(ToroForgeValidationError) as refused:
            await self.send()
        self.assertEqual(str(refused.exception), "Clinic wallet is not active")


class ProjectWalletTests(WalletTestCase):
    async def test_every_balance_together_against_the_project_wallet(self):
        self.db.add_all([
            Wallet(id=uuid4(), dso_id=self.dso_id, wallet_type=WalletType.DSO_TREASURY, name="A", currency="USD",
                   cached_balance_minor=7000),
            Wallet(id=uuid4(), clinic_id=self.lagoon.id, wallet_type=WalletType.CLINIC, name="B", currency="USD",
                   cached_balance_minor=3000),
            Wallet(id=uuid4(), clinic_id=self.harbour.id, wallet_type=WalletType.CLINIC, name="C", currency="NGN",
                   cached_balance_minor=999999),  # another currency is not counted against dollars
        ])
        await self.db.commit()
        payments = SimpleNamespace(get_address_balance=AsyncMock(return_value={"result": True, "bal_dollar": "95.50"}))
        with patch.object(project_wallet, "pay_to_address", return_value="0xproject"):
            found = await project_wallet.compare(self.db, payments)
        payments.get_address_balance.assert_awaited_once_with(address="0xproject")
        self.assertEqual((found.balances_minor, found.project_minor, found.short_minor), (10000, 9550, 450))

    async def test_nothing_short_when_the_project_wallet_holds_more(self):
        found = project_wallet.Comparison(currency="USD", balances_minor=10000, project_minor=10300)
        self.assertEqual(found.short_minor, 0)

    def test_top_ups_are_paid_to_the_project_address_or_else_the_admin_address(self):
        with patch.object(project_wallet.settings, "toroforge_project_address", " 0xproject "), \
                patch.object(project_wallet.settings, "toroforge_admin", "0xadmin"):
            self.assertEqual(project_wallet.pay_to_address(), "0xproject")
        with patch.object(project_wallet.settings, "toroforge_project_address", ""), \
                patch.object(project_wallet.settings, "toroforge_admin", "0xadmin"):
            self.assertEqual(project_wallet.pay_to_address(), "0xadmin")


class DailyCheckTests(unittest.IsolatedAsyncioTestCase):
    """The worker's sweep compares once a day, and only counts a day done when ToroForge answered."""

    async def asyncSetUp(self):
        from app.infrastructure.workers import appointments
        self.worker = appointments
        self.redis = SimpleNamespace(exists=AsyncMock(return_value=0), set=AsyncMock())
        self.compare = AsyncMock(return_value=project_wallet.Comparison("USD", 10000, 10000))
        session = AsyncMock()
        self.client = SimpleNamespace(aclose=AsyncMock())
        toroforge = MagicMock(return_value=self.client, toroforge_breaker=None)
        for active in (patch.object(appointments, "async_redis", self.redis),
                       patch.object(appointments.project_wallet, "compare", self.compare),
                       patch.object(appointments, "worker_session", lambda: session),
                       patch.object(appointments, "ToroForgeClient", toroforge),
                       patch.object(appointments, "get_toroforge_config", lambda: None)):
            active.start()
            self.addCleanup(active.stop)

    async def test_compared_once_then_left_for_a_day(self):
        with self.assertLogs("app.infrastructure.workers.appointments", "INFO") as logs:
            await self.worker._check_project_wallet()
        self.compare.assert_awaited_once()
        self.redis.set.assert_awaited_once_with(self.worker.PROJECT_WALLET_CHECKED, "1", ex=24 * 60 * 60)
        self.client.aclose.assert_awaited_once()
        self.assertIn("covers the customers' balances", logs.output[0])
        self.redis.exists.return_value = 1
        await self.worker._check_project_wallet()
        self.compare.assert_awaited_once()  # not again the same day

    async def test_a_shortfall_is_an_error_for_our_team(self):
        self.compare.return_value = project_wallet.Comparison("USD", 10000, 9000)
        with self.assertLogs("app.infrastructure.workers.appointments", "ERROR") as logs:
            await self.worker._check_project_wallet()
        self.assertIn("holds less than the customers' balances", logs.output[0])
        self.assertEqual(logs.records[0].short_minor, 1000)

    async def test_toroforge_not_answering_is_asked_again_on_the_next_sweep(self):
        self.compare.side_effect = ToroForgeTimeoutError("0xproject did not answer")
        with self.assertLogs("app.infrastructure.workers.appointments", "WARNING") as logs:
            await self.worker._check_project_wallet()
        self.redis.set.assert_not_awaited()
        self.assertNotIn("0xproject", logs.output[0])  # ToroForge's words can repeat the address
        self.client.aclose.assert_awaited_once()


class RouteTests(TransferTestCase):
    """The routes as the wallet pages call them."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from httpx import ASGITransport
        from main import app
        from app.infrastructure.database import get_db
        from app.security import oauth2
        self.signed_in = self.tola
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[oauth2.get_current_user] = lambda: self.signed_in
        self.addCleanup(app.dependency_overrides.clear)
        limiter = patch("app.infrastructure.middleware.async_redis", SimpleNamespace(eval=AsyncMock(return_value=1)))
        limiter.start()
        self.addCleanup(limiter.stop)
        self.app = ASGITransport(app=app)  # the tests' guard stops httpx reaching anything else

    async def post(self, path, body, headers=None):
        from httpx import Request
        response = await self.app.handle_async_request(Request("POST", f"http://test{path}", json=body,
                                                               headers=headers or {}))
        await response.aread()
        return response

    async def test_a_new_wallet_is_201_and_the_same_again_200(self):
        await self.db.delete(self.treasury)
        await self.db.commit()
        created = await self.post(f"/toroforge/dsos/{self.dso_id}/wallet", {"name": "Bright Smiles Group"})
        self.assertEqual(created.status_code, 201)
        body = created.json()
        self.assertEqual(normalize_address(body["address"]), body["address"])
        self.assertEqual({key: body[key] for key in ("scope_type", "dso_id", "name", "status", "currency")},
                         {"scope_type": "dso", "dso_id": str(self.dso_id), "name": "Bright Smiles Group",
                          "status": "active", "currency": "USD"})
        self.assertNotIn("clinic_id", body)
        again = await self.post(f"/toroforge/dsos/{self.dso_id}/wallet", {"name": "Bright Smiles Group"})
        self.assertEqual((again.status_code, again.json()["wallet_id"]), (200, body["wallet_id"]))

    async def test_another_wallets_name_is_fine_and_a_blank_one_400(self):
        other = await self.post(f"/toroforge/dsos/{self.dso_id}/clinics/{self.lagoon.id}/wallet", {"name": "harbour"})
        self.assertEqual(other.status_code, 403)  # Lagoon is not one of this DSO's clinics: Tola has no say there
        await self.db.delete(self.clinic_wallet)
        await self.db.commit()
        self.signed_in = self.kemi  # the clinic's team opens its wallet (the DSO runs no DSO clinic)
        same_name = await self.post(f"/toroforge/dsos/{self.dso_id}/clinics/{self.harbour.id}/wallet",
                                    {"name": "BRIGHT smiles"})
        self.assertEqual((same_name.status_code, same_name.json()["name"]), (201, "BRIGHT smiles"))
        self.assertNotEqual(same_name.json()["address"], self.treasury_address)
        await self.db.delete(await self.db.get(Wallet, UUID(same_name.json()["wallet_id"])))
        await self.db.commit()
        blank = await self.post(f"/toroforge/dsos/{self.dso_id}/clinics/{self.harbour.id}/wallet", {"name": "  "})
        self.assertEqual((blank.status_code, blank.json()["detail"]), (400, "Give the wallet a name."))

    async def test_a_transfer_is_201_and_done(self):
        path = f"/toroforge/dsos/{self.dso_id}/clinics/{self.harbour_id}/wallet-transfer"
        to = self.harbour_address
        response = await self.post(path, {"to_address": to, "amount": "25", "currency": "USD"},
                                   headers={"Idempotency-Key": "k1"})
        self.assertEqual((response.status_code, response.json()["status"]), (201, "completed"))
        short = await self.post(path, {"to_address": to, "amount": "1000", "currency": "USD"},
                                headers={"Idempotency-Key": "k2"})
        self.assertEqual((short.status_code, short.json()["detail"]),
                         (409, "DSO treasury wallet has insufficient balance"))
        await self.db.refresh(self.signed_in)  # the refusal rolled back, which expired every row
        wrong = await self.post(path, {"to_address": self.treasury_address, "amount": "1", "currency": "USD"},
                                headers={"Idempotency-Key": "k3"})
        self.assertEqual((wrong.status_code, wrong.json()["detail"]), (400, "That address is not Harbour's wallet"))
        missing = await self.post(path, {"amount": "1", "currency": "USD"}, headers={"Idempotency-Key": "k4"})
        self.assertEqual(missing.status_code, 422)  # no address, no transfer


if __name__ == "__main__":
    unittest.main()
