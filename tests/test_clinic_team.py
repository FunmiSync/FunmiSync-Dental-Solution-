"""Who is on a clinic's team, and what being on it lets you do.

The owner's rule (2026-11-25): the DSO runs the business (money, new clinics, switching
clinics off, the overview); each clinic's team runs that clinic. A clinic's team is everyone
with an active role in it, plus the owner of a stand-alone clinic (the person who registered
it). Owning the DSO, or holding a DSO role, opens no DSO clinic: no clinic pages, no clinic
settings, no clinic alerts, until someone puts you on that clinic's team.
"""
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from local_database import close_local_session, local_session
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import (
    AlertEmail,
    Dso, RegisteredClinics, RoleAssignment, RoleType, ScopeType, UserNotification, Users, Wallet, WalletType,
)
from app.security import rbac, wallet_access
from app.security.encryption import encrypt_secret
from app.infrastructure import line_queue
from app.services import alert_emails, notification_service, sync_alerts
from app.services.billing.wallet_transfer_service import ToroForgeWalletTransferService
from app.services.errors import NotFound

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


class ClinicTeamTestCase(unittest.IsolatedAsyncioTestCase):
    """Bright Smiles is a DSO owned by Tola. Its clinic Harbour was registered by Kemi, who
    became Harbour's admin; Sade works there as staff. Femi owns Lagoon, a stand-alone clinic."""

    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        self.email = AsyncMock()
        for active in (patch.object(alert_emails, "send_email", self.email),
                       patch.object(line_queue, "ring_alert_emails", AsyncMock()),
                       patch.object(sync_alerts, "invalidate_dso_clinic_list_cache", AsyncMock())):
            active.start()
            self.addCleanup(active.stop)

        self.tola = await self.user("tola")
        self.dso = Dso(id=uuid4(), name="Bright Smiles", user_id=self.tola.id)
        self.db.add(self.dso)
        await self.db.commit()
        await self.dso_role(self.tola, RoleType.ADMIN)  # registration makes the DSO's creator its admin
        self.harbour = await self.clinic("Harbour", owner=self.tola, dso=self.dso)  # a DSO clinic's owner is the DSO's
        self.kemi = await self.user("kemi")
        await self.role(self.kemi, self.harbour, RoleType.ADMIN)
        self.sade = await self.user("sade")
        await self.role(self.sade, self.harbour, RoleType.STAFF)

        self.femi = await self.user("femi")
        self.lagoon = await self.clinic("Lagoon", owner=self.femi)
        await self.role(self.femi, self.lagoon, RoleType.ADMIN)  # registration makes the owner its admin

    async def user(self, name):
        user = Users(id=uuid4(), username=name, email=f"{name}@clinic.example", password="x")
        self.db.add(user)
        await self.db.commit()
        return user

    async def clinic(self, name, *, owner, dso=None):
        clinic = RegisteredClinics(
            id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=1, clinic_timezone="UTC",
            od_developer_key=encrypt_secret("key"), od_customer_key=encrypt_secret("key"),
            crm_api_key=encrypt_secret("key"), location_id="location", calendar_id=encrypt_secret("calendar"),
            owner_id=owner.id, dso_id=dso.id if dso else None)
        self.db.add(clinic)
        await self.db.commit()
        return clinic

    async def role(self, user, clinic, role):
        assignment = RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.CLINIC, role=role,
                                    clinic_id=clinic.id, is_active=True)
        self.db.add(assignment)
        await self.db.commit()
        return assignment

    async def dso_role(self, user, role):
        self.db.add(RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.DSO, role=role,
                                   dso_id=self.dso.id, is_active=True))
        await self.db.commit()

    async def leaves(self, user, clinic):
        """Their role in the clinic is switched off, the way removing a member will do it."""
        for assignment in (await self.db.scalars(select(RoleAssignment).where(
                RoleAssignment.user_id == user.id, RoleAssignment.clinic_id == clinic.id))).all():
            assignment.is_active = False
        await self.db.commit()

    async def can_open(self, user, clinic) -> bool:
        return await self._passes(rbac.require_clinic_access, user, clinic)

    async def can_manage(self, user, clinic) -> bool:
        return await self._passes(rbac.require_clinic_manage, user, clinic)

    async def _passes(self, check, user, clinic) -> bool:
        try:
            await check(self.db, user.id, clinic.id)
        except HTTPException as refused:
            self.assertEqual(refused.status_code, 403)
            return False
        return True

    async def alert(self, clinic, code="chair_mapping"):
        return await sync_alerts.raise_alert(self.db, clinic, audience=sync_alerts.CLINIC, code=code,
                                             message="No chair is mapped for this calendar")

    async def notified(self):
        """Who has a notification row (whether or not their bell shows it)."""
        rows = (await self.db.scalars(select(UserNotification))).all()
        users = {user.id: user.username for user in (await self.db.scalars(select(Users))).all()}
        return sorted(users[row.user_id] for row in rows)

    async def bell(self, user, unread_only=False):
        return await notification_service.list_notifications(
            self.db, user_id=user.id, unread_only=unread_only, limit=50)


class WhoRunsAClinicTests(ClinicTeamTestCase):
    async def test_the_dso_owner_cannot_open_or_change_a_clinic_they_are_not_on_the_team_of(self):
        self.assertFalse(await self.can_open(self.tola, self.harbour))
        self.assertFalse(await self.can_manage(self.tola, self.harbour))

    async def test_on_the_clinic_team_the_dso_owner_is_like_anyone_else_there(self):
        assignment = await self.role(self.tola, self.harbour, RoleType.STAFF)
        self.assertTrue(await self.can_open(self.tola, self.harbour))
        self.assertFalse(await self.can_manage(self.tola, self.harbour))  # staff look, they do not change
        assignment.role = RoleType.MANAGER  # one role per person per clinic: promoted, not added
        await self.db.commit()
        self.assertTrue(await self.can_manage(self.tola, self.harbour))

    async def test_a_dso_role_opens_no_clinic(self):
        lanre = await self.user("lanre")
        await self.dso_role(lanre, RoleType.ADMIN)
        self.assertFalse(await self.can_open(lanre, self.harbour))
        self.assertFalse(await self.can_manage(lanre, self.harbour))

    async def test_the_clinic_admin_and_manager_run_it_and_staff_only_look(self):
        dayo = await self.user("dayo")
        await self.role(dayo, self.harbour, RoleType.MANAGER)
        self.assertEqual([await self.can_manage(user, self.harbour) for user in (self.kemi, dayo, self.sade)],
                         [True, True, False])
        self.assertTrue(await self.can_open(self.sade, self.harbour))

    async def test_a_member_who_leaves_is_out(self):
        await self.leaves(self.kemi, self.harbour)
        self.assertFalse(await self.can_open(self.kemi, self.harbour))
        self.assertFalse(await self.can_manage(self.kemi, self.harbour))

    async def test_a_standalone_owner_always_sees_their_clinic_and_runs_it_as_its_admin(self):
        self.assertTrue(await self.can_open(self.femi, self.lagoon))
        self.assertTrue(await self.can_manage(self.femi, self.lagoon))
        await self.leaves(self.femi, self.lagoon)
        self.assertTrue(await self.can_open(self.femi, self.lagoon))  # still the owner, still on the team

    async def test_one_clinics_team_opens_no_other_clinic(self):
        self.assertFalse(await self.can_open(self.femi, self.harbour))
        self.assertFalse(await self.can_open(self.kemi, self.lagoon))


class WhoHandlesClinicMoneyTests(ClinicTeamTestCase):
    """A clinic creates its own wallet (its admin or manager). Money reaches a clinic under a DSO
    only by transfer from the DSO: its admins and managers disburse from the DSO treasury to the
    DSO's own clinics. Nobody funds a DSO clinic's wallet directly; a stand-alone clinic funds its own."""

    async def wallet(self, clinic):
        wallet = Wallet(id=uuid4(), clinic_id=clinic.id, dso_id=clinic.dso_id, wallet_type=WalletType.CLINIC)
        self.db.add(wallet)
        await self.db.commit()
        return wallet

    async def funds(self, user, wallet) -> bool:
        try:
            await wallet_access.require_wallet_funding_access(db=self.db, user_id=user.id, wallet=wallet)
        except HTTPException as refused:
            self.assertEqual(refused.status_code, 403)
            return False
        return True

    async def test_nobody_funds_a_dso_clinics_wallet_directly_the_dso_transfers_to_it(self):
        harbour = await self.wallet(self.harbour)
        self.assertEqual([await self.funds(user, harbour) for user in (self.kemi, self.sade, self.tola)],
                         [False, False, False])  # its admin, its staff, the DSO's admin
        with self.assertRaises(HTTPException) as refused:
            await wallet_access.require_wallet_funding_access(db=self.db, user_id=self.tola.id, wallet=harbour)
        self.assertEqual(refused.exception.detail, "Clinics under a DSO receive funds by transfer from the DSO")

    async def test_the_dso_funds_its_own_wallet(self):
        treasury = Wallet(id=uuid4(), dso_id=self.dso.id, wallet_type=WalletType.DSO_TREASURY)
        self.db.add(treasury)
        await self.db.commit()
        self.assertEqual([await self.funds(user, treasury) for user in (self.tola, self.kemi)], [True, False])

    async def test_a_standalone_clinic_funds_its_own_wallet(self):
        self.assertTrue(await self.funds(self.femi, await self.wallet(self.lagoon)))

    async def test_only_the_dsos_admins_and_managers_disburse(self):
        # The transfer endpoint's own check (/dsos/{dso_id}/clinics/{clinic_id}/wallet-transfer).
        with self.assertRaises(HTTPException):
            await rbac.require_dso_manage(self.db, self.kemi.id, self.dso.id)  # the clinic's admin
        await rbac.require_dso_manage(self.db, self.tola.id, self.dso.id)

    async def test_the_dso_disburses_only_to_its_own_clinics(self):
        client = AsyncMock()
        service = ToroForgeWalletTransferService(self.db, client)
        for clinic in (self.lagoon, await self.clinic("Elsewhere", owner=self.femi, dso=await self.other_dso())):
            with self.assertRaisesRegex(ToroForgeValidationError, "does not belong to this DSO"):
                await service.transfer_from_dso_to_clinic(
                    dso_id=self.dso.id, clinic_id=clinic.id, amount="10.00", currency="USD",
                    idempotency_key=f"pay-{clinic.clinic_name}", initiated_by_user_id=self.tola.id)
        self.assertEqual(client.mock_calls, [])  # refused before ToroForge is asked anything

    async def other_dso(self):
        dso = Dso(id=uuid4(), name="Other Group", user_id=self.femi.id)
        self.db.add(dso)
        await self.db.commit()
        return dso

    async def creates(self, user, clinic, dso) -> bool:
        try:
            await wallet_access.require_dso_clinic_wallet_create_access(
                db=self.db, user_id=user.id, dso_id=dso.id, clinic_id=clinic.id)
        except HTTPException as refused:
            self.assertEqual(refused.status_code, 403)
            return False
        return True

    async def test_the_dso_clinics_admin_creates_its_wallet_and_staff_do_not(self):
        self.assertTrue(await self.creates(self.kemi, self.harbour, self.dso))
        self.assertFalse(await self.creates(self.sade, self.harbour, self.dso))

    async def test_the_dso_owner_creates_it_only_from_the_clinic_team(self):
        self.assertFalse(await self.creates(self.tola, self.harbour, self.dso))
        await self.role(self.tola, self.harbour, RoleType.MANAGER)
        self.assertTrue(await self.creates(self.tola, self.harbour, self.dso))

    async def test_a_standalone_owner_creates_their_clinics_wallet(self):
        await wallet_access.require_standalone_clinic_wallet_create_access(
            db=self.db, user_id=self.femi.id, clinic_id=self.lagoon.id)


class WhoHearsAboutAProblemTests(ClinicTeamTestCase):
    async def test_a_dso_clinic_alert_reaches_its_team_and_not_the_dso_owner(self):
        await self.alert(self.harbour)
        self.assertEqual(await self.notified(), ["kemi", "sade"])

    async def test_on_the_clinic_team_the_dso_owner_hears_too(self):
        await self.role(self.tola, self.harbour, RoleType.STAFF)
        await self.alert(self.harbour)
        self.assertEqual(await self.notified(), ["kemi", "sade", "tola"])

    async def test_a_deactivated_account_hears_nothing(self):
        self.sade.is_active = False
        await self.db.commit()
        await self.alert(self.harbour)
        self.assertEqual(await self.notified(), ["kemi"])

    async def test_a_standalone_clinic_alert_reaches_its_owner_once(self):
        await self.alert(self.lagoon)
        self.assertEqual(await self.notified(), ["femi"])  # the owner and its admin: one person, one row

    async def test_a_worker_that_stops_once_the_alert_is_saved_has_already_told_the_team(self):
        # The alert and its notifications are saved together. Saved apart, a stop in between
        # left an alert nobody heard of: the event's next try finds it open and notifies no one.
        real_commit = AsyncSession.commit

        async def then_stop(session):
            await real_commit(session)
            raise SystemExit("worker stopped")
        with patch.object(AsyncSession, "commit", then_stop), self.assertRaises(SystemExit):
            await self.alert(self.harbour)
        await self.db.rollback()  # only what was saved counts
        await self.db.refresh(self.harbour)
        self.assertEqual(await self.notified(), ["kemi", "sade"])
        self.email.assert_not_awaited()  # the line never sends it

        await self.alert(self.harbour)  # the event is tried again
        self.assertEqual(await self.notified(), ["kemi", "sade"])  # each told once
        await alert_emails.send_due(self.db)  # the email job: the email was saved with the alert
        self.email.assert_awaited_once()  # Kemi, once

    async def test_an_alert_another_worker_opened_a_moment_ago_is_shared(self):
        # Two workers can both find no open alert; the database lets one of them add it. The
        # other's insert is undone on its own: it shares that alert, and keeps its unsaved work.
        first = await self.alert(self.harbour)
        self.harbour.clinic_name = "Harbour Dental"  # the caller's unsaved work
        look = sync_alerts._open_alert
        looks = []

        async def missed_the_other_workers_alert(db, *args):
            looks.append(args)
            return None if len(looks) == 1 else await look(db, *args)
        with patch.object(sync_alerts, "_open_alert", missed_the_other_workers_alert):
            shared = await self.alert(self.harbour)

        self.assertEqual(shared.id, first.id)
        self.assertEqual(self.harbour.clinic_name, "Harbour Dental")  # still loaded, still changed
        self.assertEqual(await self.notified(), ["kemi", "sade"])  # told once
        self.assertEqual(await self.db.scalar(select(RegisteredClinics.clinic_name).where(
            RegisteredClinics.id == self.harbour.id)), "Harbour Dental")

    async def test_our_teams_alert_notifies_no_clinic_member(self):
        with self.assertLogs("app.services.sync_alerts", "ERROR"):  # our team hears through the logs
            await sync_alerts.raise_alert(self.db, self.harbour, audience=sync_alerts.INTERNAL,
                                          code=sync_alerts.DEAD_QUEUE, message="CRM changes wait in the dead queue")
        self.assertEqual(await self.notified(), [])
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(AlertEmail)), 0)  # nothing to send

    async def test_a_dso_clinic_with_no_manager_or_admin_emails_nobody_rather_than_the_dso_owner(self):
        await self.leaves(self.kemi, self.harbour)
        self.assertEqual(await sync_alerts.clinic_managers(self.db, self.harbour), [])
        alert = await self.alert(self.harbour)
        self.email.assert_not_awaited()
        self.assertIn("Nobody to email", alert.email_error)

    async def test_once_someone_manages_the_clinic_a_later_sighting_emails_them(self):
        await self.leaves(self.kemi, self.harbour)
        alert = await self.alert(self.harbour)  # nobody to email yet
        sade = await self.db.scalar(select(RoleAssignment).where(RoleAssignment.user_id == self.sade.id))
        sade.role = RoleType.MANAGER
        await self.db.commit()

        alert = await self.alert(self.harbour)  # the problem is seen again
        await alert_emails.send_due(self.db)
        self.assertEqual([call.kwargs["to"] for call in self.email.await_args_list], [self.sade.email])
        self.assertIsNotNone((await self.db.get(type(alert), alert.id, populate_existing=True)).emailed_at)

    async def test_a_standalone_clinic_with_no_manager_or_admin_emails_its_owner(self):
        await self.leaves(self.femi, self.lagoon)
        self.assertEqual([user.username for user in await sync_alerts.clinic_managers(self.db, self.lagoon)],
                         ["femi"])


class TheBellTests(ClinicTeamTestCase):
    async def test_a_member_who_leaves_no_longer_sees_the_clinics_alerts(self):
        await self.alert(self.harbour)
        [notification] = (await self.bell(self.sade)).items
        await self.leaves(self.sade, self.harbour)

        page = await self.bell(self.sade)
        self.assertEqual((page.items, page.unread), ([], 0))
        with self.assertRaises(NotFound):  # looks like no notification at all
            await notification_service.mark_notification_read(
                self.db, user_id=self.sade.id, notification_id=notification.id)
        self.assertEqual(await notification_service.mark_all_read(self.db, user_id=self.sade.id), 0)

    async def test_the_row_is_kept_so_a_member_who_comes_back_sees_it_again_unread(self):
        await self.alert(self.harbour)
        await self.leaves(self.sade, self.harbour)
        await notification_service.mark_all_read(self.db, user_id=self.sade.id)  # touches nothing hidden
        await self.role(self.sade, self.harbour, RoleType.STAFF)
        page = await self.bell(self.sade, unread_only=True)
        self.assertEqual((len(page.items), page.unread), (1, 1))

    async def test_leaving_one_clinic_hides_only_that_clinics_alerts(self):
        await self.role(self.sade, self.lagoon, RoleType.STAFF)
        await self.alert(self.harbour)
        await self.alert(self.lagoon)
        self.assertEqual((await self.bell(self.sade)).unread, 2)
        await self.leaves(self.sade, self.harbour)

        page = await self.bell(self.sade)
        self.assertEqual(([item.clinic_name for item in page.items], page.unread), (["Lagoon"], 1))
        self.assertEqual(await notification_service.mark_all_read(self.db, user_id=self.sade.id), 1)

    async def test_alerts_the_dso_owner_got_under_the_old_rule_are_hidden(self):
        alert = await self.alert(self.harbour)
        if "tola" not in await self.notified():  # the old rule wrote this row; the new one does not
            self.db.add(UserNotification(id=uuid4(), user_id=self.tola.id, alert_id=alert.id))
            await self.db.commit()
        page = await self.bell(self.tola)
        self.assertEqual((page.items, page.unread), ([], 0))


if __name__ == "__main__":
    unittest.main()
