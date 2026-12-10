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

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from local_database import close_local_session, local_session
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.controllers.errors import status_code_for
from app.controllers.workspaces import team_members as team_routes
from app.infrastructure.cache.team_member_cache import clinic_team_members_scope, dso_team_members_scope
from app.infrastructure.cache.versioned import NOTED
from app.models.entities import (
    AlertEmail, Audit_logs, LedgerDirection, LedgerEntryType, LedgerStatus, WalletLedgerEntry,
    Dso, RegisteredClinics, RoleAssignment, RoleType, ScopeType, UserNotification, Users, Wallet, WalletType,
)
from app.schemas.api import change_team_member_role_request
from app.security import rbac, wallet_access
from app.security.encryption import encrypt_secret
from app.infrastructure import line_queue
from app.services import alert_emails, notification_service, sync_alerts
from app.services.billing.wallet_transfer_service import ToroForgeWalletTransferService
from app.services import billing_service
from app.services.errors import NotFound, ServiceError
from clinic_rows import connections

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
        user = Users(id=uuid4(), full_name=name, email=f"{name}@clinic.example", password="x")
        self.db.add(user)
        await self.db.commit()
        return user

    async def clinic(self, name, *, owner, dso=None):
        clinic = RegisteredClinics(
            id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=1, clinic_timezone="UTC",
            integrations=connections(), owner_id=owner.id, dso_id=dso.id if dso else None)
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
        users = {user.id: user.full_name for user in (await self.db.scalars(select(Users))).all()}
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
        self.assertEqual([user.full_name for user in await sync_alerts.clinic_managers(self.db, self.lagoon)],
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


class ClearingTheBellTests(ClinicTeamTestCase):
    """Clearing takes a notice out of one person's own bell (owner, 2026-12-09): one at a time,
    or all of it. The clinic's problem itself stays open on the clinic's page."""

    async def test_clearing_one_takes_only_it_out_and_only_for_its_reader(self):
        await self.role(self.sade, self.lagoon, RoleType.STAFF)
        first = await self.alert(self.harbour)
        await self.alert(self.lagoon)
        notice = next(item for item in (await self.bell(self.sade)).items if item.clinic_name == "Harbour")
        await notification_service.clear_notification(self.db, user_id=self.sade.id, notification_id=notice.id)
        page = await self.bell(self.sade)
        self.assertEqual(([item.clinic_name for item in page.items], page.unread), (["Lagoon"], 1))
        self.assertEqual(len((await self.bell(self.kemi)).items), 1)  # Kemi's own is untouched
        self.assertIsNone((await self.db.get(type(first), first.id, populate_existing=True)).resolved_at)

    async def test_another_persons_notice_cannot_be_cleared(self):
        await self.alert(self.harbour)
        [notice] = (await self.bell(self.kemi)).items
        with self.assertRaises(NotFound):
            await notification_service.clear_notification(self.db, user_id=self.sade.id, notification_id=notice.id)
        self.assertEqual(len((await self.bell(self.kemi)).items), 1)

    async def test_a_hidden_notice_cannot_be_cleared_and_shows_again_on_coming_back(self):
        await self.alert(self.harbour)
        [notice] = (await self.bell(self.sade)).items
        await self.leaves(self.sade, self.harbour)
        with self.assertRaises(NotFound):
            await notification_service.clear_notification(self.db, user_id=self.sade.id, notification_id=notice.id)
        self.assertEqual(await notification_service.clear_all(self.db, user_id=self.sade.id), 0)
        await self.role(self.sade, self.harbour, RoleType.STAFF)
        self.assertEqual(len((await self.bell(self.sade)).items), 1)

    async def test_clear_all_empties_only_the_readers_bell(self):
        await self.role(self.sade, self.lagoon, RoleType.STAFF)
        await self.alert(self.harbour)
        await self.alert(self.lagoon)
        await notification_service.mark_all_read(self.db, user_id=self.sade.id)  # read ones go too
        self.assertEqual(await notification_service.clear_all(self.db, user_id=self.sade.id), 2)
        page = await self.bell(self.sade)
        self.assertEqual((page.items, page.unread), ([], 0))
        self.assertEqual(len((await self.bell(self.kemi)).items), 1)
        self.assertEqual(len((await self.bell(self.femi)).items), 1)

    async def test_a_cleared_problem_seen_again_while_open_does_not_come_back(self):
        await self.alert(self.harbour)
        await notification_service.clear_all(self.db, user_id=self.sade.id)
        await self.alert(self.harbour)  # the same problem, still open: no new notice
        self.assertEqual((await self.bell(self.sade)).items, [])

    async def test_a_new_problem_after_one_was_fixed_comes_back(self):
        await self.alert(self.harbour)
        await notification_service.clear_all(self.db, user_id=self.sade.id)
        await sync_alerts.resolve_codes(self.db, self.harbour, ["chair_mapping"])
        await self.alert(self.harbour)
        self.assertEqual(len((await self.bell(self.sade)).items), 1)

    async def test_the_routes_answer_204_and_how_many_were_cleared(self):
        from app.controllers import notifications as routes
        await self.role(self.sade, self.lagoon, RoleType.STAFF)
        await self.alert(self.harbour)
        await self.alert(self.lagoon)
        [notice, _] = (await self.bell(self.sade)).items
        answer = await routes.clear_my_notification(notice.id, current_user=self.sade, db=self.db)
        self.assertEqual((answer.status_code, answer.body), (204, b""))
        self.assertEqual((await routes.clear_my_notifications(current_user=self.sade, db=self.db)).cleared, 1)


if __name__ == "__main__":
    unittest.main()


class ChangingTheTeamTestCase(ClinicTeamTestCase):
    """The routes are called as the app calls them: the route's own check (who may manage the
    team), then the team's rules (services.team_member_service). An answer is the member's row, 204
    for a removal, or the status code of a refusal."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dayo = await self.user("dayo")
        await self.role(self.dayo, self.harbour, RoleType.MANAGER)

    async def change(self, who, member, role, *, clinic=None):
        payload = change_team_member_role_request(role=role)
        if clinic is None:
            call = team_routes.change_dso_team_member_role(self.dso.id, member.id, payload, current_user=who, db=self.db)
        else:
            call = team_routes.change_clinic_team_member_role(clinic.id, member.id, payload, current_user=who,
                                                              db=self.db)
        return await self.answer(call)

    async def remove(self, who, member, *, clinic=None):
        if clinic is None:
            call = team_routes.remove_dso_team_member(self.dso.id, member.id, current_user=who, db=self.db)
        else:
            call = team_routes.remove_clinic_team_member(clinic.id, member.id, current_user=who, db=self.db)
        return await self.answer(call)

    async def answer(self, call):
        """Why the last refusal said no is kept in self.why."""
        self.why = None
        try:
            answer = await call
        except HTTPException as refused:
            self.why = refused.detail
            return refused.status_code
        except ServiceError as refused:
            self.why = refused.detail
            return status_code_for(refused)
        return 204 if answer is None else answer

    async def role_of(self, user, clinic=None):
        """Their active role in the clinic's team (or the DSO's), or None."""
        in_team = (RoleAssignment.clinic_id == clinic.id) if clinic else (RoleAssignment.dso_id == self.dso.id)
        return await self.db.scalar(select(RoleAssignment.role).where(
            RoleAssignment.user_id == user.id, in_team, RoleAssignment.is_active.is_(True)))

    async def logged(self):
        """The team changes in the audit logs: (whose log, who, what)."""
        rows = (await self.db.scalars(select(Audit_logs).where(
            Audit_logs.action.in_(["member_role_changed", "member_removed"])).order_by(Audit_logs.created_at))).all()
        return [("clinic" if row.clinic_id else "dso", row.actor_name, row.summary) for row in rows]

    def page_rebuilt(self, scope):
        return scope in self.db.info.get(NOTED, set())


class ChangingARoleTests(ChangingTheTeamTestCase):
    async def test_the_admin_makes_staff_a_manager_and_back(self):
        row = await self.change(self.kemi, self.sade, "manager", clinic=self.harbour)
        self.assertEqual((row.email, row.role, row.scope), ("sade@clinic.example", "manager", "clinic"))
        self.assertTrue(await self.can_manage(self.sade, self.harbour))
        self.assertTrue(self.page_rebuilt(clinic_team_members_scope(clinic_id=self.harbour.id)))

        row = await self.change(self.kemi, self.sade, "staff", clinic=self.harbour)
        self.assertEqual(row.role, "staff")
        self.assertFalse(await self.can_manage(self.sade, self.harbour))
        self.assertEqual(await self.logged(), [
            ("clinic", "kemi", "Changed sade (sade@clinic.example) from Staff to Manager"),
            ("clinic", "kemi", "Changed sade (sade@clinic.example) from Manager to Staff")])

    async def test_asking_for_the_role_they_have_changes_nothing(self):
        # e.g. the same request sent again after a timeout: the same answer, no second log row
        row = await self.change(self.kemi, self.sade, "staff", clinic=self.harbour)
        self.assertEqual(row.role, "staff")
        self.assertEqual(await self.logged(), [])

    async def test_only_the_admin_changes_roles(self):
        bola = await self.user("bola")
        await self.role(bola, self.harbour, RoleType.STAFF)
        self.assertEqual(await self.change(self.dayo, bola, "manager", clinic=self.harbour), 403)  # a manager
        self.assertEqual(await self.change(self.sade, bola, "manager", clinic=self.harbour), 403)  # staff
        self.assertEqual(await self.role_of(bola, self.harbour), RoleType.STAFF)

    async def test_nobody_changes_their_own_role_or_the_admins(self):
        self.assertEqual(await self.change(self.kemi, self.kemi, "staff", clinic=self.harbour), 403)
        self.assertEqual(self.why, "You cannot change your own role")
        ade = await self.user("ade")
        await self.role(ade, self.harbour, RoleType.ADMIN)  # a second admin, from before these rules
        self.assertEqual(await self.change(self.kemi, ade, "staff", clinic=self.harbour), 403)
        self.assertEqual(self.why, "The admin's role cannot be changed")
        self.assertEqual(await self.role_of(ade, self.harbour), RoleType.ADMIN)
        self.assertEqual(await self.logged(), [])

    async def test_someone_not_on_the_team_is_not_found(self):
        self.assertEqual(await self.change(self.kemi, self.femi, "manager", clinic=self.harbour), 404)

    async def test_the_dsos_admin_changes_roles_in_the_dsos_team_only(self):
        lanre = await self.user("lanre")
        await self.dso_role(lanre, RoleType.STAFF)
        row = await self.change(self.tola, lanre, "manager")
        self.assertEqual((row.role, row.scope), ("manager", "dso"))
        self.assertTrue(self.page_rebuilt(dso_team_members_scope(dso_id=self.dso.id)))
        self.assertEqual(await self.logged(), [("dso", "tola", "Changed lanre (lanre@clinic.example) from Staff to Manager")])
        # The DSO runs the business, each clinic's team the clinic: the DSO's admin changes no clinic role.
        self.assertEqual(await self.change(self.tola, self.sade, "manager", clinic=self.harbour), 403)


class RemovingAMemberTests(ChangingTheTeamTestCase):
    async def test_the_admin_removes_a_manager_or_staff_and_they_are_out_at_once(self):
        self.assertEqual(await self.remove(self.kemi, self.dayo, clinic=self.harbour), 204)
        self.assertEqual(await self.remove(self.kemi, self.sade, clinic=self.harbour), 204)
        for user in (self.dayo, self.sade):
            self.assertFalse(await self.can_open(user, self.harbour))
        self.assertTrue(self.page_rebuilt(clinic_team_members_scope(clinic_id=self.harbour.id)))
        self.assertEqual(await self.logged(), [
            ("clinic", "kemi", "Removed dayo (dayo@clinic.example), who was Manager"),
            ("clinic", "kemi", "Removed sade (sade@clinic.example), who was Staff")])

    async def test_a_manager_removes_staff_only(self):
        bola = await self.user("bola")
        await self.role(bola, self.harbour, RoleType.MANAGER)
        self.assertEqual(await self.remove(self.dayo, bola, clinic=self.harbour), 403)
        self.assertEqual(await self.remove(self.dayo, self.kemi, clinic=self.harbour), 403)
        self.assertEqual(await self.remove(self.dayo, self.sade, clinic=self.harbour), 204)
        self.assertEqual([await self.role_of(user, self.harbour) for user in (bola, self.kemi, self.sade)],
                         [RoleType.MANAGER, RoleType.ADMIN, None])

    async def test_staff_remove_nobody(self):
        bola = await self.user("bola")
        await self.role(bola, self.harbour, RoleType.STAFF)
        self.assertEqual(await self.remove(self.sade, bola, clinic=self.harbour), 403)

    async def test_nobody_removes_themselves_or_the_admin(self):
        for who in (self.dayo, self.kemi):
            self.assertEqual(await self.remove(who, who, clinic=self.harbour), 403)
            self.assertEqual(self.why, "You cannot remove yourself")
        ade = await self.user("ade")
        await self.role(ade, self.harbour, RoleType.ADMIN)  # a second admin, from before these rules
        self.assertEqual(await self.remove(self.kemi, ade, clinic=self.harbour), 403)
        self.assertEqual(self.why, "The admin cannot be removed")
        self.assertEqual(await self.logged(), [])

    async def test_removing_someone_removed_already_succeeds_again(self):
        # The answer to the first removal was lost (a timeout) and the page sends it again.
        self.assertEqual(await self.remove(self.kemi, self.sade, clinic=self.harbour), 204)
        self.assertEqual(await self.remove(self.kemi, self.sade, clinic=self.harbour), 204)
        self.assertEqual(len(await self.logged()), 1)

    async def test_someone_never_on_the_team_is_not_found(self):
        self.assertEqual(await self.remove(self.kemi, self.femi, clinic=self.harbour), 404)

    async def test_a_manager_cannot_remove_someone_the_admin_made_a_manager_meanwhile(self):
        # Sade's staff role is already loaded in this session; the admin's change is saved by
        # another. The removal reads the role again once it holds it, and sees a manager.
        loaded = await self.db.scalar(select(RoleAssignment).where(
            RoleAssignment.user_id == self.sade.id, RoleAssignment.clinic_id == self.harbour.id))
        self.assertEqual(loaded.role, RoleType.STAFF)
        async with async_sessionmaker(self.engine, expire_on_commit=False)() as other:
            row = await other.scalar(select(RoleAssignment).where(
                RoleAssignment.user_id == self.sade.id, RoleAssignment.clinic_id == self.harbour.id))
            row.role = RoleType.MANAGER
            await other.commit()
        self.assertEqual(await self.remove(self.dayo, self.sade, clinic=self.harbour), 403)
        self.assertEqual(self.why, "A manager can only remove staff")
        self.assertEqual(await self.role_of(self.sade, self.harbour), RoleType.MANAGER)

    async def test_each_team_on_its_own(self):
        lanre = await self.user("lanre")
        await self.dso_role(lanre, RoleType.MANAGER)
        await self.role(lanre, self.harbour, RoleType.STAFF)
        self.assertEqual(await self.remove(self.tola, lanre), 204)
        self.assertIsNone(await self.role_of(lanre))
        self.assertTrue(await self.can_open(lanre, self.harbour))  # still on Harbour's team
        self.assertEqual(await self.logged(), [("dso", "tola", "Removed lanre (lanre@clinic.example), who was Manager")])
        # A DSO role manages no clinic's team, and one clinic's admin no other clinic's.
        self.assertEqual(await self.remove(self.tola, self.sade, clinic=self.harbour), 403)
        self.assertEqual(await self.remove(self.femi, self.sade, clinic=self.harbour), 403)
        self.assertEqual(await self.role_of(self.sade, self.harbour), RoleType.STAFF)


class WhoseActivityAWalletPageShowsTests(ClinicTeamTestCase):
    """Owner, 2026-12-09: the DSO's page shows the treasury's own activity, each clinic's page its own."""

    async def test_a_transfer_shows_once_on_each_side(self):
        treasury = Wallet(id=uuid4(), dso_id=self.dso.id, wallet_type=WalletType.DSO_TREASURY,
                          cached_balance_minor=1_234_050)
        harbour = Wallet(id=uuid4(), dso_id=self.dso.id, clinic_id=self.harbour.id, wallet_type=WalletType.CLINIC,
                         cached_balance_minor=92_400)
        self.db.add_all([treasury, harbour])
        await self.db.commit()
        now = datetime.now(timezone.utc)
        for wallet, other, kind, direction, balance in (
                (treasury, harbour, LedgerEntryType.TRANSFER_OUT, LedgerDirection.DEBIT, 1_234_050),
                (harbour, treasury, LedgerEntryType.TRANSFER_IN, LedgerDirection.CREDIT, 92_400)):
            self.db.add(WalletLedgerEntry(
                id=uuid4(), wallet_id=wallet.id, counterparty_wallet_id=other.id, entry_type=kind,
                direction=direction, status=LedgerStatus.POSTED, amount_minor=50_000, balance_after_minor=balance,
                idempotency_key=f"transfer:{kind.value}", posted_at=now))
        await self.db.commit()

        dso_page = await billing_service._build_dso_billing_command_center(self.db, dso_id=self.dso.id)
        self.assertEqual([(row.wallet_label, row.direction, row.balance_after_minor) for row in dso_page.recent_ledger],
                         [("DSO Treasury", "debit", 1_234_050)])
        clinic_page = await billing_service._build_clinic_billing_command_center(self.db, clinic_id=self.harbour.id)
        self.assertEqual([(row.wallet_label, row.direction) for row in clinic_page.recent_ledger],
                         [("Harbour", "credit")])
