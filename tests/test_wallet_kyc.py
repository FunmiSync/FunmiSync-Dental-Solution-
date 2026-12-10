"""KYC on a custodial wallet, and who ever sees or changes its password.

The owner's rule (2026-12-03): customers never hold a wallet's password. FumiSync makes it
when the wallet is created, keeps it encrypted and uses it for them. It is shown once, by
POST /kyc, so an admin or manager can complete KYC with ToroForge. The first time the KYC
status check hears from ToroForge that KYC is verified, the server gives the wallet a new
password, in that same request, and from then on POST /kyc answers "already verified"
instead of showing it. Nobody can rotate a password over the internet: our team does it
with tools.wallet_password. Every look at the password, every refusal, the verification
and each rotation are written to the wallet's audit log, with who did it.

Bright Smiles is a DSO run by Tola (its admin); Harbour is one of its clinics. Femi owns
Lagoon, a stand-alone clinic. ToroForge is faked: nothing leaves this machine.
"""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from test_clinic_team import ClinicTeamTestCase
from app.controllers.billing import toroforge_kyc as kyc_routes
from app.controllers.billing import toroforge_wallet_creation as creation_routes
from app.infrastructure.providers.toroforge.exceptions import (ToroForgeNotReachedError, ToroForgeTimeoutError,
                                                               ToroForgeWalletCreationError)
from app.models.entities import Audit_logs, ExternalOperation, RoleType, Wallet, WalletStatus, WalletType
from app.schemas.api import toroforge_wallet_create_response
from app.security.encryption import decode_json_secret, decode_secret, encrypt_secret
from app.services.billing import wallet_service as wallet_service_module
from app.services.audit_logs import person
from app.services.billing.kyc_service import ToroForgeKYCService
from app.services.billing.types import ToroForgeProvisionWalletResult
from app.services.billing.wallet_service import ToroForgeWalletService

ROOT = Path(__file__).resolve().parents[1]
SHOWN_FOR_KYC = "password-shown-for-kyc"

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


class WalletKycTestCase(ClinicTeamTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        cache = patch.object(wallet_service_module, "invalidate_billing_scope", AsyncMock())
        cache.start()
        self.addCleanup(cache.stop)
        self.bola = await self.user("bola")
        await self.dso_role(self.bola, RoleType.STAFF)
        self.treasury = await self.wallet(dso=self.dso)
        self.lagoon_wallet = await self.wallet(clinic=self.lagoon)

        # ToroForge: whether the address passed KYC, and the keystore that changes passwords.
        self.toroforge_says = {"verified": True, "provider": "toronet"}
        self.kyc_client = SimpleNamespace(
            check_address_verified=AsyncMock(side_effect=lambda address, currency: dict(self.toroforge_says)),
            client=SimpleNamespace(config=SimpleNamespace(connectw_url="https://kyc.invalid/")))
        self.keystore = SimpleNamespace(update_key_password=AsyncMock(return_value={"result": True}),
                                        verify_key=AsyncMock(return_value=True))
        self.wallets = ToroForgeWalletService(self.db, self.keystore, AsyncMock())
        self.kyc = ToroForgeKYCService(self.db, self.kyc_client, wallets=self.wallets)

    async def wallet(self, *, clinic=None, dso=None):
        """A clinic's wallet (a DSO clinic's carries its DSO too), or a DSO's treasury."""
        dso_id = dso.id if dso else clinic.dso_id
        wallet = Wallet(id=uuid4(), clinic_id=clinic.id if clinic else None, dso_id=dso_id,
                        wallet_type=WalletType.CLINIC if clinic else WalletType.DSO_TREASURY,
                        status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0,
                        external_wallet_address=f"0x{uuid4().hex}", kyc_verified=False,
                        external_wallet_password_encrypted=encrypt_secret(SHOWN_FOR_KYC))
        self.db.add(wallet)
        await self.db.commit()
        return wallet

    def request(self):
        return SimpleNamespace(state=SimpleNamespace(request_id="request-1"),
                               url=SimpleNamespace(path="/toroforge/wallets/kyc"), method="POST")

    async def start_kyc(self, user, wallet, *, csrf="token"):
        """POST /toroforge/wallets/{wallet_id}/kyc, as the route runs it."""
        return await kyc_routes.start_wallet_kyc(
            wallet.id, self.request(), current_user=user, db=self.db, csrf_cookie="token", csrf_header=csrf,
            kyc_service=self.kyc)

    async def check_status(self, user, wallet):
        """GET /toroforge/wallets/{wallet_id}/kyc-status?refresh=true: the "I'm done" button."""
        return await kyc_routes.get_wallet_kyc_status(
            wallet.id, self.request(), refresh=True, current_user=user, db=self.db, kyc_service=self.kyc)

    async def password(self, wallet) -> str:
        return decode_secret(await self.db.scalar(
            select(Wallet.external_wallet_password_encrypted).where(Wallet.id == wallet.id)))

    async def verified(self, wallet) -> bool:
        return await self.db.scalar(select(Wallet.kyc_verified).where(Wallet.id == wallet.id))

    async def audit(self, wallet, action=None) -> list[dict]:
        """The wallet's audit rows, oldest first: who did it, which log it is in, and its details decrypted."""
        query = select(Audit_logs).where(Audit_logs.entity_type == "wallet", Audit_logs.entity_id == str(wallet.id))
        if action:
            query = query.where(Audit_logs.action == action)
        rows = (await self.db.scalars(query.order_by(Audit_logs.created_at))).all()
        return [{**decode_json_secret(row.details["encrypted"]), "action": row.action, "status": row.status,
                 "source": row.source, "clinic_id": row.clinic_id, "dso_id": row.dso_id, "shown": row.shown,
                 "by_user_id": row.actor_user_id, "by_email": row.actor_email, "summary": row.summary}
                for row in rows]


class StartingKycTests(WalletKycTestCase):
    async def test_an_admin_gets_the_link_and_password_before_kyc_and_it_is_recorded(self):
        url, password = await self.start_kyc(self.tola, self.treasury)
        self.assertEqual(url, f"https://kyc.invalid/KYC/project-verify?address={self.treasury.external_wallet_address}")
        self.assertEqual(password, SHOWN_FOR_KYC)
        [row] = await self.audit(self.treasury, "kyc_started")
        self.assertEqual((row["status"], row["by_user_id"], row["by_email"], row["dso_id"], row["clinic_id"], row["shown"]),
                         ("success", self.tola.id, self.tola.email, self.dso.id, None, True))
        self.assertEqual(row["summary"], "Opened KYC for the DSO's wallet")

    async def test_a_standalone_clinics_admin_does_its_kyc(self):
        _, password = await self.start_kyc(self.femi, self.lagoon_wallet)
        self.assertEqual(password, SHOWN_FOR_KYC)
        [row] = await self.audit(self.lagoon_wallet, "kyc_started")
        self.assertEqual((row["clinic_id"], row["by_user_id"], row["shown"]), (self.lagoon.id, self.femi.id, True))

    async def test_only_admins_and_managers_start_kyc_and_every_refusal_is_recorded(self):
        harbour_wallet = await self.wallet(clinic=self.harbour)
        refusals = [(self.bola, self.treasury),       # the DSO's staff
                    (self.kemi, self.treasury),       # a clinic's admin, no DSO role
                    (self.kemi, harbour_wallet),      # a DSO clinic: its KYC is the DSO's
                    (self.femi, self.treasury)]       # a stranger to the DSO
        for user, wallet in refusals:
            with self.subTest(user=user.full_name), self.assertRaises(HTTPException) as refused:
                await self.start_kyc(user, wallet)
            self.assertEqual(refused.exception.status_code, 403)
        rows = await self.audit(self.treasury, "kyc_refused") + await self.audit(harbour_wallet, "kyc_refused")
        self.assertEqual(sorted((row["by_user_id"], row["status"]) for row in rows),
                         sorted((user.id, "refused") for user, _ in refusals))
        self.assertTrue(all(row["reason"] for row in rows))
        self.assertEqual(await self.audit(self.treasury, "kyc_started"), [])

    async def test_once_kyc_is_verified_the_password_is_never_shown_again(self):
        await self.check_status(self.tola, self.treasury)
        with self.assertRaises(HTTPException) as refused:
            await self.start_kyc(self.tola, self.treasury)
        self.assertEqual((refused.exception.status_code, refused.exception.detail),
                         (409, "KYC has already been verified for this wallet"))
        [row] = await self.audit(self.treasury, "kyc_refused")
        self.assertEqual((row["by_user_id"], row["status"], row["reason"]),
                         (self.tola.id, "refused", "KYC has already been verified for this wallet"))

    async def test_starting_kyc_needs_the_csrf_token(self):
        with self.assertRaises(HTTPException) as refused:
            await self.start_kyc(self.tola, self.treasury, csrf=None)
        self.assertEqual(refused.exception.status_code, 403)
        self.assertEqual(await self.audit(self.treasury, "kyc_started"), [])


class KycVerifiedReplacesThePasswordTests(WalletKycTestCase):
    async def test_the_check_that_first_sees_kyc_verified_replaces_the_password(self):
        answer = await self.check_status(self.tola, self.treasury)
        self.assertTrue(answer["verified"])
        new_password = await self.password(self.treasury)
        self.assertNotEqual(new_password, SHOWN_FOR_KYC)
        self.keystore.update_key_password.assert_awaited_once_with(
            address=self.treasury.external_wallet_address, old_password=SHOWN_FOR_KYC, new_password=new_password)
        self.assertTrue(await self.verified(self.treasury))
        [rotated] = [row for row in await self.audit(self.treasury) if "rotat" in row["action"]]
        self.assertEqual((rotated["source"], rotated["reason"]), ("system", "kyc_verified"))
        self.assertFalse(rotated["shown"])  # the password change is ours: no log shows it
        [row] = await self.audit(self.treasury, "kyc_verified")
        self.assertEqual((row["by_user_id"], row["summary"], row["shown"]),
                         (self.tola.id, "KYC verified for the DSO's wallet", True))

    async def test_kyc_verified_and_its_log_row_are_saved_together_or_not_at_all(self):
        # The database drops the connection on the save that holds the "KYC verified" row.
        # Nothing of that save may be kept on its own: not a verified wallet without its row.
        real_commit, failed = self.db.commit, []

        async def commit():
            holds_the_row = any(isinstance(row, Audit_logs) and row.action == "kyc_verified" for row in self.db.new)
            if holds_the_row and not failed:
                failed.append(True)
                raise OperationalError("COMMIT", {}, Exception("connection dropped"))
            await real_commit()

        with patch.object(self.db, "commit", commit), \
                self.assertRaises((OperationalError, ToroForgeWalletCreationError)):  # the dropped connection
            await self.kyc.check_wallet_kyc_status(wallet_id=self.treasury.id, checked_by=self.tola)
        self.assertEqual(failed, [True])
        for row in (self.treasury, self.tola):  # the rollback expired the test's copies (a request
            await self.db.refresh(row)            # gets a fresh session and user every time)
        self.assertFalse(await self.verified(self.treasury))
        self.assertEqual(await self.audit(self.treasury, "kyc_verified"), [])

        # The next check finishes it: ToroForge already has the new password, so it is not
        # changed again; the wallet is verified and the row written, once.
        await self.check_status(self.tola, self.treasury)
        self.assertTrue(await self.verified(self.treasury))
        self.keystore.update_key_password.assert_awaited_once()
        self.assertEqual(await self.password(self.treasury),
                         self.keystore.update_key_password.await_args.kwargs["new_password"])
        [row] = await self.audit(self.treasury, "kyc_verified")
        self.assertEqual((row["by_user_id"], row["summary"], row["shown"]),
                         (self.tola.id, "KYC verified for the DSO's wallet", True))

    async def test_checking_again_changes_nothing(self):
        await self.check_status(self.tola, self.treasury)
        password = await self.password(self.treasury)
        answer = await self.check_status(self.bola, self.treasury)  # anyone on the team may look
        self.assertTrue(answer["verified"])
        self.assertEqual(await self.password(self.treasury), password)
        self.keystore.update_key_password.assert_awaited_once()
        self.assertEqual(len(await self.audit(self.treasury, "kyc_verified")), 1)

    async def test_not_verified_yet_changes_nothing_and_the_password_still_works_for_kyc(self):
        self.toroforge_says = {"verified": False}
        answer = await self.check_status(self.tola, self.treasury)
        self.assertFalse(answer["verified"])
        self.keystore.update_key_password.assert_not_awaited()
        self.assertEqual((await self.password(self.treasury), await self.verified(self.treasury)),
                         (SHOWN_FOR_KYC, False))
        _, password = await self.start_kyc(self.tola, self.treasury)
        self.assertEqual(password, SHOWN_FOR_KYC)

    async def test_when_the_password_cannot_be_replaced_the_wallet_stays_unverified_until_it_is(self):
        # Never reached ToroForge: nothing changed there, so the next check simply tries again.
        self.keystore.update_key_password.side_effect = [ToroForgeNotReachedError("circuit breaker is open"),
                                                         {"result": True}]
        with self.assertRaises(HTTPException) as failed:
            await self.check_status(self.tola, self.treasury)
        self.assertEqual(failed.exception.status_code, 502)
        self.assertEqual((await self.password(self.treasury), await self.verified(self.treasury)),
                         (SHOWN_FOR_KYC, False))
        self.assertEqual(await self.audit(self.treasury, "kyc_verified"), [])

        answer = await self.check_status(self.tola, self.treasury)
        self.assertTrue(answer["verified"])
        self.assertNotEqual(await self.password(self.treasury), SHOWN_FOR_KYC)

    async def test_a_change_toroforge_may_have_made_is_confirmed_before_the_wallet_is_verified(self):
        # Timed out: ToroForge may have the new password, or not. Nothing new is sent; the next
        # checks ask ToroForge which password works, and only the new one finishes the job.
        self.keystore.update_key_password.side_effect = ToroForgeTimeoutError("no answer")
        with self.assertRaises(HTTPException) as failed:
            await self.check_status(self.tola, self.treasury)
        self.assertEqual(failed.exception.status_code, 502)
        candidate = decode_json_secret((await self.db.scalar(select(ExternalOperation))).secrets_encrypted)["new_password"]

        self.keystore.verify_key.return_value = False
        with self.assertRaises(HTTPException) as unsure:
            await self.check_status(self.tola, self.treasury)
        self.assertEqual(unsure.exception.status_code, 503)
        self.assertIn("check again in a few minutes", unsure.exception.detail)
        self.assertFalse(await self.verified(self.treasury))

        self.keystore.verify_key.return_value = True
        answer = await self.check_status(self.tola, self.treasury)
        self.assertTrue(answer["verified"])
        self.assertEqual(await self.password(self.treasury), candidate)
        self.keystore.update_key_password.assert_awaited_once()

    async def test_a_wallet_another_check_just_verified_is_not_rotated_again(self):
        await self.check_status(self.tola, self.treasury)
        rotated = await self.wallets.update_wallet_password(
            wallet_id=self.treasury.id, source="system", why={"reason": "kyc_verified"}, verified_by=person(self.tola))
        self.assertFalse(rotated)
        self.keystore.update_key_password.assert_awaited_once()

    async def test_a_check_that_loses_the_race_changes_and_records_nothing(self):
        # Two "I'm done" clicks: the other check verified the wallet after this one read it.
        await self.db.execute(update(Wallet).where(Wallet.id == self.treasury.id).values(kyc_verified=True)
                              .execution_options(synchronize_session=False))  # this check's copy is left as read
        await self.db.commit()
        self.assertFalse(self.treasury.kyc_verified)  # this check's copy is from before
        answer = await self.check_status(self.tola, self.treasury)
        self.assertTrue(answer["verified"])
        self.keystore.update_key_password.assert_not_awaited()
        self.assertEqual(await self.audit(self.treasury, "kyc_verified"), [])  # the other check records it

    async def test_kyc_that_toroforge_withdraws_opens_kyc_again(self):
        await self.check_status(self.tola, self.treasury)
        password = await self.password(self.treasury)
        self.toroforge_says = {"verified": False}
        await self.check_status(self.tola, self.treasury)
        self.assertFalse(await self.verified(self.treasury))
        _, shown = await self.start_kyc(self.tola, self.treasury)
        self.assertEqual(shown, password)
        self.toroforge_says = {"verified": True}
        await self.check_status(self.tola, self.treasury)
        self.assertNotEqual(await self.password(self.treasury), password)  # the one shown is replaced again


class NoCustomerEverHoldsThePasswordTests(unittest.TestCase):
    def test_creating_a_wallet_returns_no_password(self):
        result = ToroForgeProvisionWalletResult(wallet_id=uuid4(), external_wallet_address="0xabc",
                                                external_wallet_username="brightsmiles")
        response = creation_routes._created_wallet_response(result, scope_type="dso", dso_id=uuid4())
        self.assertNotIn("password", " ".join(response))
        self.assertNotIn("password", " ".join(toroforge_wallet_create_response.model_fields))
        self.assertNotIn("password", " ".join(field.name for field in
                                              ToroForgeProvisionWalletResult.__dataclass_fields__.values()))

    def test_no_route_can_rotate_a_password(self):
        import main
        self.assertEqual([route.path for route in main.app.routes if "password/rotate" in getattr(route, "path", "")], [])
        for path in (ROOT / "app/controllers").rglob("*.py"):
            called = {node.attr for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Attribute)}
            with self.subTest(controller=str(path.relative_to(ROOT))):
                self.assertNotIn("update_wallet_password", called)


class TeamToolTests(WalletKycTestCase):
    async def test_our_team_rotates_with_the_tool_and_it_is_recorded(self):
        from tools import wallet_password
        await self.check_status(self.tola, self.treasury)
        before = await self.password(self.treasury)
        summary = await wallet_password.rotate(self.db, self.wallets, self.treasury.id,
                                               by="Funmi", note="may have leaked")
        self.assertIn("new password", summary)
        self.assertNotIn(await self.password(self.treasury), summary)  # never printed
        self.assertNotEqual(await self.password(self.treasury), before)
        self.assertTrue(await self.verified(self.treasury))  # the tool leaves KYC alone
        tool_rows = [row for row in await self.audit(self.treasury) if row["source"] == "tools"]
        self.assertEqual([(row["by"], row["note"]) for row in tool_rows], [("Funmi", "may have leaked")])


if __name__ == "__main__":
    unittest.main()
