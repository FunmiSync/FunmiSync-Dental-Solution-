"""A clinic's team is told when money from its DSO reaches the clinic's wallet (owner, 2026-12-10).

Everyone on the clinic's team gets a notice in the bell when the money lands: ToroForge confirmed it
at once, the worker or our team confirmed it later, or it was found made after being marked not
sent. Never when it is sent, and never for one that failed: the team only hears of money that came.
"""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select

from app.models.entities import RoleAssignment, RoleType, ScopeType, UserNotification, Users, Wallet
from app.services import notification_service, reconciliation_service as reconciliation
from app.services.billing import transfer_confirmation, transfer_notices
from test_stuck_operations import (TransferTestCase, setUpModule, tearDownModule,  # noqa: F401 (the module's guard)
                                   toronet_record)

ARRIVED = "Your DSO (Bisi) sent $25.00 to Test's wallet."


class ClinicTeamTestCase(TransferTestCase):
    """Test, the clinic Bisi sends to, has Kemi (its admin) and Sade (its staff) on its team."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.kemi = await self.member("Kemi", RoleType.ADMIN)
        self.sade = await self.member("Sade", RoleType.STAFF)

    async def member(self, name, role, user=None):
        user = user or Users(id=uuid4(), full_name=name, email=f"{name.lower()}@clinic.example", password="unused")
        self.db.add_all([user, RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.CLINIC, role=role,
                                              clinic_id=self.clinic_id, is_active=True)])
        await self.db.commit()
        return user

    async def bell(self, user):
        page = await notification_service.list_notifications(self.db, user_id=user.id, unread_only=False, limit=20)
        return [(item.kind, item.message, item.dso_id, item.clinic_id, item.clinic_name) for item in page.items]

    def told(self, words=ARRIVED):
        return [("wallet_topped_up", words, None, self.clinic_id, "Test")]

    async def clinic_told(self):
        """Who has the clinic's notice (not the DSO's transfer_update), by name."""
        rows = (await self.db.scalars(select(UserNotification).where(UserNotification.dso_id.is_(None)))).all()
        names = {user.id: user.full_name for user in (await self.db.scalars(select(Users))).all()}
        return sorted(names[row.user_id] for row in rows)


class WhenTheTeamIsToldTests(ClinicTeamTestCase):
    async def test_confirmed_at_once_the_clinics_whole_team_is_told(self):
        self.toroforge_answers("TX-NOW")
        self.assertEqual((await self.send())["status"], "completed")
        for user in (self.kemi, self.sade):
            self.assertEqual(await self.bell(user), self.told(), user.full_name)
        self.assertEqual(await self.clinic_told(), ["Kemi", "Sade"])
        self.assertEqual(await self.bell(self.bisi), [])  # the DSO sent it: its log has it

    async def test_nothing_while_it_is_being_confirmed_then_told_when_toronet_shows_it(self):
        await self.stuck_transfer()
        self.assertEqual(await self.clinic_told(), [])  # sent, not landed: nothing yet
        await self.all_older(timedelta(minutes=2))
        self.toronet.return_value = [toronet_record("0xhash", 25.0, self.started + timedelta(seconds=3))]
        self.assertEqual(await self.confirm(), transfer_confirmation.ARRIVED)
        self.assertEqual(await self.bell(self.kemi), self.told())
        self.assertEqual(await self.clinic_told(), ["Kemi", "Sade"])

    async def test_confirmed_by_our_team_the_clinic_is_told(self):
        item = await self.stuck_transfer()
        await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi", note="seen in ToroForge",
                                     fields={"TX_ID": "TX-CONFIRMED"})
        self.assertEqual(await self.bell(self.sade), self.told())

    async def test_one_that_was_not_sent_tells_the_clinic_nothing(self):
        await self.stuck_transfer()
        await self.all_older(timedelta(hours=2))
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.assertEqual(await self.clinic_told(), [])

    async def test_one_that_arrives_after_all_tells_the_clinic_once(self):
        await self.stuck_transfer()
        await self.all_older(timedelta(hours=2))
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.toronet.reset_mock()
        self.toronet.return_value = [toronet_record("0xlate", 25.0, self.started + timedelta(minutes=3))]
        self.assertEqual(await transfer_confirmation.watch_late(self.db, self.fake_providers_checks), 1)
        self.assertEqual(await self.bell(self.kemi), self.told())
        self.assertEqual(await transfer_confirmation.watch_late(self.db, self.fake_providers_checks), 0)
        self.assertEqual(await self.clinic_told(), ["Kemi", "Sade"])

    async def test_a_send_that_failed_tells_nobody(self):
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError
        self.client.make_inter_wallet_transfer.side_effect = ToroForgeNotReachedError("down")
        with self.assertRaises(ToroForgeNotReachedError):
            await self.send()
        self.assertEqual(await self.clinic_told(), [])

    async def test_the_same_request_again_tells_nobody_twice(self):
        self.toroforge_answers("TX-NOW")
        await self.send(key="once")
        self.assertTrue((await self.send(key="once"))["reused"])
        self.assertEqual(await self.clinic_told(), ["Kemi", "Sade"])


class WhatTheTeamIsToldTests(ClinicTeamTestCase):
    async def test_the_sender_on_the_clinics_team_is_not_told(self):
        await self.member("Bisi", RoleType.STAFF, user=self.bisi)
        self.toroforge_answers("TX-NOW")
        await self.send()
        self.assertEqual(await self.clinic_told(), ["Kemi", "Sade"])

    async def test_someone_who_left_the_clinic_is_not_told(self):
        for role in (await self.db.scalars(select(RoleAssignment).where(RoleAssignment.user_id == self.sade.id))).all():
            role.is_active = False
        await self.db.commit()
        self.toroforge_answers("TX-NOW")
        await self.send()
        self.assertEqual(await self.clinic_told(), ["Kemi"])

    async def test_a_sender_whose_account_is_gone_is_your_dso(self):
        transfer = SimpleNamespace(id=uuid4(), initiated_by_user_id=None, amount_minor=125000, currency="USD")
        await transfer_notices.tell_clinic(self.db, transfer, await self.db.get(Wallet, self.receiver.id))
        await self.db.commit()
        self.assertEqual(await self.bell(self.kemi), self.told("Your DSO sent $1,250.00 to Test's wallet."))

    async def test_should_telling_fail_the_money_still_arrives(self):
        self.toroforge_answers("TX-NOW")
        with patch.object(transfer_notices, "_tell", AsyncMock(side_effect=RuntimeError("broken"))), \
                self.assertLogs("app.services.billing.transfer_notices", "ERROR"):
            self.assertEqual((await self.send())["status"], "completed")
        self.assertEqual(await self.balances(), (7500, 2500))
        self.assertEqual(await self.clinic_told(), [])

    async def test_a_notice_half_written_when_telling_fails_is_undone_with_it(self):
        async def half(db, transfer, receiver):
            db.add(UserNotification(id=uuid4(), user_id=self.kemi.id, kind="wallet_topped_up",
                                    clinic_id=self.clinic_id, message="half"))
            await db.flush()
            raise RuntimeError("broken after a notice")
        self.toroforge_answers("TX-NOW")
        with patch.object(transfer_notices, "_tell", half), self.assertLogs("app.services.billing.transfer_notices"):
            await self.send()
        self.assertEqual(await self.clinic_told(), [])
        self.assertEqual(await self.balances(), (7500, 2500))


if __name__ == "__main__":
    unittest.main()
