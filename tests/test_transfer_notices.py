"""A clinic's team is told when money from its DSO reaches the clinic's wallet (owner, 2026-12-10).

A transfer is a move in FumiSync's own ledger: nothing to confirm with ToroForge, so the money lands
the moment the transfer is saved, and the clinic's team is told in that same transaction. Everyone
on the team gets a notice in the bell, once; never the person who sent it, never someone who has
left the clinic, and never for a transfer that was refused: the team only hears of money that came.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import select

from local_database import close_local_session, local_session
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import (
    Dso, RegisteredClinics, RoleAssignment, RoleType, ScopeType, UserNotification, Users, Wallet, WalletStatus,
    WalletType,
)
from app.services import notification_service
from app.services.billing import transfer_notices
from app.services.billing.wallet_transfer_service import WalletTransferService
from clinic_rows import connections

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


ARRIVED = "Your DSO (Bisi) sent $25.00 to Test's wallet."


class ClinicTeamTestCase(unittest.IsolatedAsyncioTestCase):
    """Bright Smiles' treasury sends to Test, one of its clinics. Tola owns the DSO; Bisi, a manager
    on its team, sends the money. Test has Kemi (its admin) and Sade (its staff) on its team."""

    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        cache = patch("app.services.billing.wallet_transfer_service.invalidate_billing_scope", AsyncMock())
        cache.start()
        self.addCleanup(cache.stop)
        self.tola = Users(id=uuid4(), full_name="Tola", email="tola@dso.example", password="unused")
        self.bisi = Users(id=uuid4(), full_name="Bisi", email="bisi@dso.example", password="unused")
        dso = Dso(id=uuid4(), name="Bright Smiles", user_id=self.tola.id)
        self.dso_id = dso.id
        clinic = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Test", clinic_number=1,
                                   clinic_timezone="UTC", integrations=connections(), owner_id=uuid4(), dso_id=dso.id)
        self.clinic_id = clinic.id
        self.sender = Wallet(id=uuid4(), dso_id=self.dso_id, wallet_type=WalletType.DSO_TREASURY, name="Bright Smiles",
                             status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=10000)
        self.receiver = Wallet(id=uuid4(), clinic_id=self.clinic_id, dso_id=self.dso_id, wallet_type=WalletType.CLINIC,
                               name="Test", status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0)
        self.db.add_all([self.tola, self.bisi, dso, clinic, self.sender, self.receiver])
        self.db.add_all([RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.DSO, role=role, dso_id=dso.id)
                         for user, role in ((self.tola, RoleType.ADMIN), (self.bisi, RoleType.MANAGER))])
        await self.db.commit()
        self.receiver_address = self.receiver.address  # given by the model when saved
        self.kemi = await self.member("Kemi", RoleType.ADMIN)
        self.sade = await self.member("Sade", RoleType.STAFF)
        self.service = WalletTransferService(self.db)

    async def member(self, name, role, user=None):
        user = user or Users(id=uuid4(), full_name=name, email=f"{name.lower()}@clinic.example", password="unused")
        self.db.add_all([user, RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.CLINIC, role=role,
                                              clinic_id=self.clinic_id, is_active=True)])
        await self.db.commit()
        return user

    async def send(self, key="first", amount="25"):
        return await self.service.transfer_from_dso_to_clinic(dso_id=self.dso_id, clinic_id=self.clinic_id,
                                                              to_address=self.receiver_address, amount=amount,
                                                              currency="USD", idempotency_key=key,
                                                              initiated_by_user_id=self.bisi.id)

    async def balances(self):
        await self.db.refresh(self.sender)
        await self.db.refresh(self.receiver)
        return self.sender.cached_balance_minor, self.receiver.cached_balance_minor

    async def bell(self, user):
        page = await notification_service.list_notifications(self.db, user_id=user.id, unread_only=False, limit=20)
        return [(item.kind, item.message, item.dso_id, item.clinic_id, item.clinic_name) for item in page.items]

    def told(self, words=ARRIVED):
        return [("wallet_topped_up", words, None, self.clinic_id, "Test")]

    async def everyone_told(self):
        """Who has a notice of any kind, by name: the DSO's team included."""
        rows = (await self.db.scalars(select(UserNotification))).all()
        names = {user.id: user.full_name for user in (await self.db.scalars(select(Users))).all()}
        return sorted(names[row.user_id] for row in rows)


class WhenTheTeamIsToldTests(ClinicTeamTestCase):
    async def test_the_clinics_whole_team_is_told_once_the_moment_it_is_sent(self):
        self.assertEqual((await self.send())["status"], "completed")
        for user in (self.kemi, self.sade):
            self.assertEqual(await self.bell(user), self.told(), user.full_name)
        self.assertEqual(await self.everyone_told(), ["Kemi", "Sade"])  # the DSO sent it: its log has it

    async def test_the_same_request_again_tells_nobody_twice(self):
        await self.send(key="once")
        self.assertTrue((await self.send(key="once"))["reused"])
        self.assertEqual(await self.everyone_told(), ["Kemi", "Sade"])

    async def test_a_refused_transfer_tells_nobody(self):
        with self.assertRaisesRegex(ToroForgeValidationError, "insufficient balance"):
            await self.send(amount="100.01")
        self.assertEqual(await self.everyone_told(), [])


class WhatTheTeamIsToldTests(ClinicTeamTestCase):
    async def test_the_sender_on_the_clinics_team_is_not_told(self):
        await self.member("Bisi", RoleType.STAFF, user=self.bisi)
        await self.send()
        self.assertEqual(await self.everyone_told(), ["Kemi", "Sade"])

    async def test_someone_who_left_the_clinic_is_not_told(self):
        for role in (await self.db.scalars(select(RoleAssignment).where(RoleAssignment.user_id == self.sade.id))).all():
            role.is_active = False
        await self.db.commit()
        await self.send()
        self.assertEqual(await self.everyone_told(), ["Kemi"])

    async def test_a_sender_whose_account_is_gone_is_your_dso(self):
        transfer = SimpleNamespace(id=uuid4(), initiated_by_user_id=None, amount_minor=125000, currency="USD")
        await transfer_notices.tell_clinic(self.db, transfer, await self.db.get(Wallet, self.receiver.id))
        await self.db.commit()
        self.assertEqual(await self.bell(self.kemi), self.told("Your DSO sent $1,250.00 to Test's wallet."))

    async def test_should_telling_fail_the_money_still_arrives(self):
        with patch.object(transfer_notices, "_tell", AsyncMock(side_effect=RuntimeError("broken"))), \
                self.assertLogs("app.services.billing.transfer_notices", "ERROR"):
            self.assertEqual((await self.send())["status"], "completed")
        self.assertEqual(await self.balances(), (7500, 2500))
        self.assertEqual(await self.everyone_told(), [])

    async def test_a_notice_half_written_when_telling_fails_is_undone_with_it(self):
        async def half(db, transfer, receiver):
            db.add(UserNotification(id=uuid4(), user_id=self.kemi.id, kind="wallet_topped_up",
                                    clinic_id=self.clinic_id, message="half"))
            await db.flush()
            raise RuntimeError("broken after a notice")
        with patch.object(transfer_notices, "_tell", half), self.assertLogs("app.services.billing.transfer_notices"):
            await self.send()
        self.assertEqual(await self.everyone_told(), [])
        self.assertEqual(await self.balances(), (7500, 2500))


if __name__ == "__main__":
    unittest.main()
