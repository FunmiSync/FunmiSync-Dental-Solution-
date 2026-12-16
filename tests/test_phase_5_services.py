"""Behaviour of the services extracted from controllers in Phase 5.

Runs against in-memory SQLite and mocks; no PostgreSQL, Redis or provider access.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from fastapi.testclient import TestClient

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from local_database import close_local_session, fake_async_session, local_session
from app.models.entities import Audit_logs as AuditLogs, ClinicFirstLoad, ClinicIntegrations, Dso, MemberInvite, PracticeInstall, RegisteredClinics, RoleAssignment, RoleType, ScopeType, Users
from app.schemas.api import cliniccreate
from app.security.encryption import decode_secret
from app.security.oauth2 import hashpassword
from app.security.rbac import can_manage_clinic
from app.services import invite_service
from app.services.auth.authentication import authenticate_with_google, authenticate_with_password
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ghl.client import GhlAuthError, GhlUnavailableError
from app.integrations.practice.registry import practice_system_name
from app.services.errors import AuthenticationFailed, Conflict, Gone, InvalidRequest, NotFound, OperationFailed, PermissionDenied, TooManyRequests
from app.services.registration import RegistrationConflict, register_dso_clinic, register_standalone_clinic
from app.services.workspace_service import build_my_workspaces
from clinic_rows import connections

_guard = None


_real_ring = None


def setUpModule():
    global _guard, _real_ring
    _guard = guarded_local_services()
    _guard.__enter__()
    # New clinics and invites ring the email worker after saving their email; no worker here.
    # Set by hand, not patch(): a test class below ends with patch.stopall().
    from app.infrastructure import line_queue
    _real_ring, line_queue.ring_account_emails = line_queue.ring_account_emails, AsyncMock()


def tearDownModule():
    from app.infrastructure import line_queue
    line_queue.ring_account_emails = _real_ring
    _guard.__exit__(None, None, None)


def record_thread(calls, *, result):
    """Stand-in for a slow function that records whether it ran on the event loop."""
    def record(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            calls.append("event loop")
        except RuntimeError:
            calls.append("worker thread")
        return result
    return record


def naive_utc_now():
    # SQLite drops tzinfo when reading timestamps back; PostgreSQL timestamptz keeps it.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def clinic_payload(**changes):
    values = dict(crm_type="ghl", emr_type="opendental", clinic_name="Main Street", clinic_number=7, clinic_timezone="America/New_York",
                  od_developer_key="developer-key", od_customer_key="customer-key", crm_api_key="crm-key",
                  location_id="location", calendar_id="calendar",
                  operatory_calendar_map={"Scheduled": [{"calendar_id": "calendar", "operatories": [1]}]})
    values.update(changes)
    return cliniccreate(**values)


class ServiceTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()

    async def asyncTearDown(self):
        await close_local_session(self.db, self.engine)

    async def all_rows(self, model, **filters):
        return (await self.db.scalars(select(model).filter_by(**filters))).all()

    async def count(self, model):
        return await self.db.scalar(select(func.count()).select_from(model))

    async def user(self, email, **values):
        row = Users(id=uuid4(), full_name=email.split("@")[0], email=email, password="unused", **values)
        self.db.add(row)
        await self.db.commit()
        return row

    async def membership(self, user, role, *, dso=None, clinic=None):
        row = RoleAssignment(id=uuid4(), user_id=user.id, role=role, created_by=user.id,
                             scope_type=ScopeType.CLINIC if clinic else ScopeType.DSO,
                             dso_id=dso.id if dso else None, clinic_id=clinic.id if clinic else None)
        self.db.add(row)
        await self.db.commit()
        return row

    async def dso(self, owner, name="Bright Smiles"):
        row = Dso(id=uuid4(), name=name, user_id=owner.id)
        self.db.add(row)
        await self.db.commit()
        await self.membership(owner, RoleType.ADMIN, dso=row)
        return row

    async def clinic(self, owner, *, name="Main Street", dso=None, number=1):
        row = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=number, clinic_timezone="UTC",
                                integrations=connections(), owner_id=owner.id,
                                dso_id=dso.id if dso else None)
        self.db.add(row)
        await self.db.commit()
        return row


class ClinicRegistrationTests(ServiceTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # A stand-in for GoHighLevel's location lookup; it agrees with the form unless a test says otherwise.
        self.crm_timezone = AsyncMock(return_value="America/New_York")
        patcher = patch.object(GhlCrm, "account_timezone", self.crm_timezone)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_dso_clinic_is_owned_by_dso_owner_and_administered_by_creator(self):
        owner, manager = await self.user("owner@example.com"), await self.user("manager@example.com")
        dso = await self.dso(owner)
        with patch("app.services.registration.invalidate_dso_clinic_list_cache") as invalidate, \
                patch("app.services.registration.invalidate_dashboards") as overview:
            clinic = await register_dso_clinic(self.db, dso=dso, payload=clinic_payload(), actor_user_id=manager.id)

        self.assertEqual((clinic.owner_id, clinic.dso_id), (owner.id, dso.id))
        [admin] = await self.all_rows(RoleAssignment, clinic_id=clinic.id)
        self.assertEqual((admin.user_id, admin.role, admin.is_active), (manager.id, RoleType.ADMIN, True))
        invalidate.assert_called_once_with(dso_id=dso.id)
        overview.assert_called_once_with(dso_id=dso.id)  # a new row on the group's Overview

    async def test_a_registered_clinic_has_its_keys_tested_first_by_the_worker(self):
        # Owner, 2026-12-09: registration never waits on the keys; its start is saved with the
        # clinic, due at once, and the worker is rung after the commit (services.first_load).
        owner = await self.user("owner@example.com")
        with patch("app.infrastructure.line_queue.ring_first_load", AsyncMock()) as ring:
            clinic = await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        [start] = await self.all_rows(ClinicFirstLoad, clinic_id=clinic.id)
        self.assertEqual((start.stage, start.read_at), ("testing_keys", None))
        self.assertLessEqual(start.test_at.replace(tzinfo=timezone.utc) if start.test_at.tzinfo is None
                             else start.test_at, datetime.now(timezone.utc))
        ring.assert_awaited_once_with(clinic.id)

    async def test_clinic_credentials_and_webhook_secret_are_stored_encrypted(self):
        owner = await self.user("owner@example.com")
        clinic = await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        rows = {row.kind: row for row in await self.all_rows(ClinicIntegrations, clinic_id=clinic.id)}
        practice, crm = rows["practice"], rows["crm"]
        self.assertEqual((practice.provider, crm.provider, crm.account_ref), ("opendental", "ghl", "location"))
        for row, name, plaintext in ((crm, "api_key", "crm-key"), (practice, "developer_key", "developer-key"),
                                     (practice, "customer_key", "customer-key"), (crm, "calendar_id", "calendar")):
            with self.subTest(name=name):
                self.assertNotEqual(row.credentials[name], plaintext)
                self.assertEqual(decode_secret(row.credentials[name]), plaintext)
        self.assertTrue(decode_secret(crm.webhook_secret))
        self.assertIsNone(practice.webhook_secret)
        # Whoever registered the clinic set its keys.
        self.assertEqual((practice.keys_changed_by, crm.keys_changed_by), (owner.id, owner.id))
        self.assertEqual(clinic.operatory_calendar_map, {"Scheduled": [{"calendar_id": "calendar", "operatories": [1]}]})

    async def test_the_dental_system_is_the_one_the_clinic_chose(self):
        # The owner's decision of 2026-12-06: the EMR, like the CRM, is chosen on the form and
        # saved with the clinic; nothing in the code fixes it. The frontend offers only the
        # systems FumiSync syncs, so another name is saved as sent.
        for number, (chosen, saved, named) in enumerate((("opendental", "opendental", "OpenDental"),
                                                         (" CurveHero ", "curvehero", "curvehero"))):
            with self.subTest(chosen=chosen):
                owner = await self.user(f"owner{number}@example.com")
                clinic = await register_standalone_clinic(self.db, payload=clinic_payload(emr_type=chosen),
                                                          owner_id=owner.id)
                [practice] = await self.all_rows(ClinicIntegrations, clinic_id=clinic.id, kind="practice")
                self.assertEqual(practice.provider, saved)
                self.assertEqual(practice_system_name(clinic), named)

    async def test_a_system_installed_on_the_clinics_server_registers_without_keys_or_chairs(self):
        # Owner, 2026-12-16: Dentrix, Eaglesoft and Dentrix Enterprise connect through a program on
        # the clinic's server. The clinic types no keys; its chairs are matched once FumiSync's
        # team has linked it, and only then does its first load start.
        owner = await self.user("owner@example.com")
        payload = clinic_payload(emr_type="dentrix", od_developer_key="", od_customer_key="", operatory_calendar_map={},
                                 installer="fumisync", it_name="Sam IT", it_email="sam@it.example.com")
        clinic = await register_standalone_clinic(self.db, payload=payload, owner_id=owner.id)
        [practice] = await self.all_rows(ClinicIntegrations, clinic_id=clinic.id, kind="practice")
        self.assertEqual((practice.provider, practice.credentials), ("dentrix", {}))
        self.assertEqual(clinic.operatory_calendar_map, {})
        [install] = await self.all_rows(PracticeInstall, clinic_id=clinic.id)
        self.assertEqual((install.installer, install.it_name, install.it_email, install.install_key),
                         ("fumisync", "Sam IT", "sam@it.example.com", None))
        self.assertEqual(await self.all_rows(ClinicFirstLoad, clinic_id=clinic.id), [])

    def test_an_installed_systems_form_says_who_installs_it(self):
        fields = dict(od_developer_key="", od_customer_key="", operatory_calendar_map={})
        refused = {
            "keys": dict(emr_type="eaglesoft", installer="clinic_it", od_developer_key="k", od_customer_key=""),
            "no installer": dict(emr_type="eaglesoft"),
            "our team without the IT contact": dict(emr_type="eaglesoft", installer="fumisync"),
            "Enterprise without the IT contact": dict(emr_type="dentrix_enterprise"),
            "Enterprise by our team": dict(emr_type="dentrix_enterprise", installer="fumisync", it_name="Sam",
                                           it_email="sam@it.example.com"),
        }
        for case, changes in refused.items():
            with self.subTest(case=case), self.assertRaises(ValueError):
                clinic_payload(**{**fields, **changes})
        own_it = clinic_payload(**fields, emr_type="eaglesoft", installer="clinic_it")
        self.assertEqual((own_it.installer, own_it.it_email), ("clinic_it", None))  # their IT installs: no contact needed
        enterprise = clinic_payload(**fields, emr_type="dentrix_enterprise", it_name="Sam", it_email="sam@it.example.com")
        self.assertEqual(enterprise.installer, "clinic_it")
        with self.assertRaises(ValueError):  # the IT contact is only for those systems
            clinic_payload(installer="clinic_it")

    def test_the_form_must_say_which_dental_system(self):
        fields = clinic_payload().model_dump()
        fields.pop("emr_type")
        with self.assertRaises(ValidationError):
            cliniccreate(**fields)
        with self.assertRaises(ValidationError):
            clinic_payload(emr_type="  ")

    async def test_duplicates_are_rejected_without_writing_a_second_clinic(self):
        owner = await self.user("owner@example.com")
        dso = await self.dso(owner)
        await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        with self.assertRaisesRegex(RegistrationConflict, "You Already have a clinic created already"):
            await register_standalone_clinic(self.db, payload=clinic_payload(clinic_number=8), owner_id=owner.id)

        with patch("app.services.registration.invalidate_dso_clinic_list_cache"), \
                patch("app.services.registration.invalidate_dashboards"):
            await register_dso_clinic(self.db, dso=dso, payload=clinic_payload(), actor_user_id=owner.id)
            with self.assertRaisesRegex(RegistrationConflict, "Clinic already exist in DSO"):
                await register_dso_clinic(self.db, dso=dso, payload=clinic_payload(clinic_name="Other"), actor_user_id=owner.id)
        self.assertEqual(await self.count(RegisteredClinics), 2)

    async def test_a_timezone_the_crm_disagrees_with_is_refused_and_nothing_is_saved(self):
        owner = await self.user("owner@example.com")
        dso = await self.dso(owner)
        self.crm_timezone.return_value = "America/Chicago"

        with self.assertRaisesRegex(InvalidRequest, "GoHighLevel keeps this location's appointment times in "
                                    "America/Chicago, but the clinic's timezone was entered as America/New_York"):
            await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        with patch("app.services.registration.invalidate_dso_clinic_list_cache"), \
                patch("app.services.registration.invalidate_dashboards"), \
                self.assertRaisesRegex(InvalidRequest, "Choose America/Chicago"):
            await register_dso_clinic(self.db, dso=dso, payload=clinic_payload(), actor_user_id=owner.id)

        self.assertEqual(await self.count(RegisteredClinics), 0)
        self.crm_timezone.assert_awaited_with(api_key="crm-key", account_ref="location")

    async def test_the_same_clock_under_another_name_is_accepted(self):
        # Older GoHighLevel locations carry legacy names; US/Eastern keeps New York's time all year.
        owner = await self.user("owner@example.com")
        self.crm_timezone.return_value = "US/Eastern"
        clinic = await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        self.assertEqual(clinic.clinic_timezone, "America/New_York")  # what the clinic chose is kept

    async def test_when_the_crm_cannot_say_the_clinic_is_registered_and_that_is_logged(self):
        answers = (GhlUnavailableError("slow"), GhlAuthError("keys refused"), CircuitBreakerOpenError("open"),
                   None, "Not/A_Zone")
        for number, answer in enumerate(answers):
            with self.subTest(answer=repr(answer)):
                self.crm_timezone.side_effect = answer if isinstance(answer, Exception) else None
                self.crm_timezone.return_value = None if isinstance(answer, Exception) else answer
                owner = await self.user(f"owner{number}@example.com")
                with self.assertLogs("app.services.crm_clock", "WARNING") as logs:
                    await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
                self.assertIn("Clinic timezone not checked", logs.output[0])
        self.assertEqual(await self.count(RegisteredClinics), len(answers))

    async def test_no_database_transaction_waits_on_the_crm(self):
        owner = await self.user("owner@example.com")
        in_transaction = []

        async def answer(**_):
            in_transaction.append(self.db.in_transaction())
            return "America/New_York"
        self.crm_timezone.side_effect = answer

        await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        self.assertEqual(in_transaction, [False])


def first_check_sees_nothing(db, method="scalar"):
    """Another request saves the same thing between this request's "does it exist?" check and
    its insert (a double click, two people at once): the check finds nothing."""
    real = getattr(db, method)
    calls = []

    async def look(statement, *args, **kwargs):
        calls.append(statement)
        if len(calls) == 1:
            return SimpleNamespace(all=lambda: []) if method == "scalars" else None
        return await real(statement, *args, **kwargs)
    return patch.object(db, method, look)


class RegistrationRaceTests(ServiceTestCase):
    """The same clinic registered twice at once: the database's unique rule refuses the second
    insert, and the second request is answered like any duplicate registration."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        patcher = patch.object(GhlCrm, "account_timezone", AsyncMock(return_value="America/New_York"))
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("invalidate_dso_clinic_list_cache", "invalidate_dashboards"):
            patcher = patch(f"app.services.registration.{name}", AsyncMock())
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_a_standalone_clinic_registered_twice_at_once_is_made_once(self):
        owner = await self.user("owner@example.com")
        await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        with first_check_sees_nothing(self.db), self.assertRaises(RegistrationConflict):
            await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=owner.id)
        self.assertEqual(await self.count(RegisteredClinics), 1)
        self.assertEqual(await self.count(RoleAssignment), 1)  # no admin role for the clinic that was not made

    async def test_a_dso_clinic_number_registered_twice_at_once_is_made_once(self):
        owner = await self.user("owner@example.com")
        dso = await self.dso(owner)
        await register_dso_clinic(self.db, dso=dso, payload=clinic_payload(), actor_user_id=owner.id)
        with first_check_sees_nothing(self.db), self.assertRaises(RegistrationConflict):
            await register_dso_clinic(self.db, dso=dso, payload=clinic_payload(clinic_name="Elsewhere"),
                                      actor_user_id=owner.id)
        self.assertEqual(await self.count(RegisteredClinics), 1)

    async def test_each_rule_covers_only_its_own_kind_of_clinic(self):
        ada, bola = await self.user("ada@example.com"), await self.user("bola@example.com")
        await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=ada.id)
        await register_standalone_clinic(self.db, payload=clinic_payload(), owner_id=bola.id)  # another owner
        await register_standalone_clinic(self.db, payload=clinic_payload(clinic_name="Second"), owner_id=ada.id)
        ada_group, bola_group = await self.dso(ada), await self.dso(bola, name="Other Group")
        await register_dso_clinic(self.db, dso=ada_group, payload=clinic_payload(), actor_user_id=ada.id)
        await register_dso_clinic(self.db, dso=bola_group, payload=clinic_payload(), actor_user_id=bola.id)
        self.assertEqual(await self.count(RegisteredClinics), 5)  # names and numbers repeat across kinds and groups


@patch.object(invite_service, "_now", naive_utc_now)
@patch.object(invite_service, "invalidate_dso_team_members_cache")
@patch.object(invite_service, "invalidate_clinic_team_members_cache")
class InviteServiceTests(ServiceTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.owner = await self.user("owner@example.com")
        self.dso_row = await self.dso(self.owner)
        [self.admin] = await self.all_rows(RoleAssignment, user_id=self.owner.id)

    async def invite_dso(self, email="new@example.com", role="staff", actor=None):
        return await invite_service.create_dso_invite(self.db, dso_id=self.dso_row.id, actor=actor or self.admin,
                                                email=email, role=role, created_by=self.owner.id)

    async def test_two_invites_for_one_person_at_once_leave_one_pending(self, *_):
        await self.invite_dso()
        with first_check_sees_nothing(self.db, "scalars"), self.assertRaises(Conflict):
            await self.invite_dso(role="manager")
        pending = [row for row in await self.all_rows(MemberInvite) if row.revoked_at is None]
        self.assertEqual([row.role for row in pending], [RoleType.STAFF])

    async def test_an_invite_is_issued_under_a_lock_on_the_person_and_scope(self, *_):
        order = []
        real_scalars = self.db.scalars

        async def lock(db, name):
            order.append(("lock", name))

        async def scalars(statement, *args, **kwargs):
            order.append(("look for pending", None))
            return await real_scalars(statement, *args, **kwargs)
        with patch.object(invite_service, "hold_until_commit", lock), patch.object(self.db, "scalars", scalars):
            await self.invite_dso(email=" New@Example.com ")
            for number, name in enumerate(("North", "South"), start=1):  # two clinics of the same DSO
                clinic = await self.clinic(self.owner, name=name, dso=self.dso_row, number=number)
                await invite_service.create_clinic_invite(self.db, clinic=clinic, email="new@example.com",
                                                          role="staff", created_by=self.owner.id)
        locks = [name for step, name in order if step == "lock"]
        self.assertEqual([step for step, _ in order][:2], ["lock", "look for pending"])  # the lock comes first
        self.assertEqual(len(set(locks)), 3)  # one per scope: the DSO and each clinic wait only for themselves
        self.assertTrue(all("new@example.com" in name for name in locks))  # the same person, however typed

    async def test_a_new_invite_revokes_the_pending_one_and_stores_only_a_hash(self, *_):
        first = await self.invite_dso()
        second = await self.invite_dso(email="  NEW@example.com ")
        invites = {row.token_hash: row for row in await self.all_rows(MemberInvite)}
        self.assertEqual(len(invites), 2)
        self.assertIsNotNone(invites[invite_service.hash_token(first["invite_token"])].revoked_at)
        latest = invites[invite_service.hash_token(second["invite_token"])]
        self.assertIsNone(latest.revoked_at)
        self.assertEqual(latest.email, "new@example.com")
        self.assertNotIn(second["invite_token"], invites)
        self.assertEqual(second["message"], "Dso invite created")

    async def test_managers_may_invite_staff_but_not_other_managers(self, *_):
        manager = SimpleNamespace(role=RoleType.MANAGER)
        with self.assertRaisesRegex(PermissionDenied, "Manager can only invite staff"):
            await self.invite_dso(role="manager", actor=manager)
        self.assertEqual(await self.count(MemberInvite), 0)
        await self.invite_dso(role="staff", actor=manager)

        # A DSO role plays no part inside a clinic (owner, 2026-11-25): a DSO manager with no role
        # in the clinic cannot open its invites at all (the route checks can_manage_clinic). Who
        # may invite whom there is the clinic's own roles' business: ClinicInviteTests.
        clinic = await self.clinic(self.owner, dso=self.dso_row)
        dso_manager = await self.user("manager@example.com")
        await self.membership(dso_manager, RoleType.MANAGER, dso=self.dso_row)
        self.assertFalse(await can_manage_clinic(self.db, dso_manager.id, clinic.id))

    async def test_accept_creates_one_membership_and_consumes_the_token(self, clinic_cache, dso_cache):
        invitee = await self.user("new@example.com")
        token = (await self.invite_dso())["invite_token"]

        self.assertEqual(await invite_service.accept_invite(self.db, token=token, user=invitee),
                         {"message": "Invite accepted successfully"})
        [membership] = await self.all_rows(RoleAssignment, user_id=invitee.id)
        self.assertEqual((membership.scope_type, membership.dso_id, membership.role),
                         (ScopeType.DSO, self.dso_row.id, RoleType.STAFF))
        self.assertEqual(membership.created_by, self.owner.id)
        dso_cache.assert_called_once_with(dso_id=self.dso_row.id)
        clinic_cache.assert_not_called()

        with self.assertRaisesRegex(NotFound, "Invalid invite token"):
            await invite_service.accept_invite(self.db, token=token, user=invitee)

    async def test_accept_rejects_another_users_email_and_expired_tokens(self, *_):
        stranger = await self.user("stranger@example.com")
        token = (await self.invite_dso())["invite_token"]
        with self.assertRaisesRegex(PermissionDenied, "Invite email mismatch"):
            await invite_service.accept_invite(self.db, token=token, user=stranger)

        [invite] = await self.all_rows(MemberInvite)
        invite.expires_at = naive_utc_now() - timedelta(minutes=1)
        await self.db.commit()
        invitee = await self.user("new@example.com")
        with self.assertRaisesRegex(Gone, "Invite token expired"):
            await invite_service.accept_invite(self.db, token=token, user=invitee)
        self.assertEqual(len(await self.all_rows(RoleAssignment, user_id=invitee.id)), 0)

    async def test_an_invite_that_expires_while_its_lookup_waits_is_refused(self, *_):
        invitee = await self.user("new@example.com")
        token = (await self.invite_dso())["invite_token"]
        [invite] = await self.all_rows(MemberInvite)
        expires = invite.expires_at
        clock = [expires - timedelta(seconds=1)]  # a second before the invite expires
        real_scalar = self.db.scalar

        async def lookup_waits_for_the_row_lock(statement, *args, **kwargs):
            found = await real_scalar(statement, *args, **kwargs)
            if isinstance(found, MemberInvite):
                clock[0] = expires + timedelta(seconds=1)  # another request held the row; by now it has expired
            return found

        with patch.object(invite_service, "_now", lambda: clock[0]), \
                patch.object(self.db, "scalar", lookup_waits_for_the_row_lock), \
                self.assertRaisesRegex(Gone, "Invite token expired"):
            await invite_service.accept_invite(self.db, token=token, user=invitee)
        self.assertEqual(len(await self.all_rows(RoleAssignment, user_id=invitee.id)), 0)

    async def test_accepting_into_an_existing_membership_does_not_duplicate_it(self, *_):
        invitee = await self.user("new@example.com")
        await self.membership(invitee, RoleType.STAFF, dso=self.dso_row)
        token = (await self.invite_dso())["invite_token"]
        self.assertEqual(await invite_service.accept_invite(self.db, token=token, user=invitee),
                         {"message": "Already a member in this scope"})
        self.assertEqual(len(await self.all_rows(RoleAssignment, user_id=invitee.id)), 1)
        [invite] = await self.all_rows(MemberInvite)
        self.assertIsNotNone(invite.accepted_at)


@patch.object(invite_service, "_now", naive_utc_now)
@patch.object(invite_service, "invalidate_dso_team_members_cache")
@patch.object(invite_service, "invalidate_clinic_team_members_cache")
class ClinicInviteTests(ServiceTestCase):
    """Codex, 2026-12-06. Kemi, a manager of the DSO, registers its clinic Harbour and becomes its
    admin. Registration writes her clinic role without the DSO's id, as a clinic role should
    be: the clinic's DSO is the clinic's (one source of truth)."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.owner = await self.user("owner@example.com")
        self.dso_row = await self.dso(self.owner)
        self.kemi = await self.user("kemi@example.com")
        self.kemi_id = self.kemi.id
        await self.membership(self.kemi, RoleType.MANAGER, dso=self.dso_row)
        with patch.object(GhlCrm, "account_timezone", AsyncMock(return_value="America/New_York")), \
                patch("app.services.registration.invalidate_dso_clinic_list_cache"), \
                patch("app.services.registration.invalidate_dashboards"):
            self.harbour = await register_dso_clinic(self.db, dso=self.dso_row, payload=clinic_payload(),
                                                     actor_user_id=self.kemi.id)

    async def invite(self, email, role="staff", by=None):
        return (await invite_service.create_clinic_invite(self.db, clinic=self.harbour, email=email, role=role,
                                                          created_by=(by or self.kemi).id))["invite_token"]

    async def harbour_roles(self, user_id):
        # By id: a rollback inside the service expires the rows this session loaded.
        return await self.all_rows(RoleAssignment, user_id=user_id, scope_type=ScopeType.CLINIC)

    async def test_the_admin_who_registered_it_is_already_a_member(self, *_):
        # Was: her role (no dso_id) did not match the invite (the DSO's id), so a second role was
        # inserted, the one-role rule refused it, and she got "Failed to accept invite" every time.
        token = await self.invite("kemi@example.com")

        self.assertEqual(await invite_service.accept_invite(self.db, token=token, user=self.kemi),
                         {"message": "Already a member in this scope"})
        [role] = await self.harbour_roles(self.kemi_id)
        self.assertEqual((role.role, role.clinic_id), (RoleType.ADMIN, self.harbour.id))
        [invite] = await self.all_rows(MemberInvite)
        self.assertIsNotNone(invite.accepted_at)

    async def test_a_clinic_role_from_an_invite_has_no_dso_id_either(self, *_):
        tunde = await self.user("tunde@example.com")
        tunde_id = tunde.id
        token = await self.invite("tunde@example.com")
        self.assertEqual(await invite_service.accept_invite(self.db, token=token, user=tunde),
                         {"message": "Invite accepted successfully"})
        [role] = await self.harbour_roles(tunde_id)
        self.assertEqual((role.clinic_id, role.dso_id, role.role), (self.harbour.id, None, RoleType.STAFF))

    async def test_when_the_database_refuses_a_second_role_they_are_already_a_member(self, clinic_cache, *_):
        # Two requests at once can both find no role; the database's one-role rule refuses the
        # second. That person is a member: they are told so, not "Failed" (500).
        tunde = await self.user("tunde@example.com")
        tunde_id = tunde.id
        await self.membership(tunde, RoleType.STAFF, clinic=self.harbour)
        token = await self.invite("tunde@example.com")

        with patch.object(invite_service, "_has_active_membership", AsyncMock(side_effect=[False, True])):
            self.assertEqual(await invite_service.accept_invite(self.db, token=token, user=tunde),
                             {"message": "Already a member in this scope"})
        self.assertEqual(len(await self.harbour_roles(tunde_id)), 1)
        [invite] = await self.all_rows(MemberInvite)
        self.assertIsNotNone(invite.accepted_at)
        [log] = [row for row in await self.all_rows(AuditLogs) if row.action == "invite_accepted"]
        self.assertEqual((log.summary, log.actor_email), ("Accepted the invite as Staff; was already a member",
                                                          "tunde@example.com"))
        clinic_cache.assert_not_called()  # nothing changed on the team

    async def test_any_other_refusal_still_fails_and_keeps_the_original_error(self, *_):
        tunde = await self.user("tunde@example.com")
        tunde_id = tunde.id
        token = await self.invite("tunde@example.com")
        with patch.object(self.db, "commit", AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("other")))), \
                self.assertRaisesRegex(OperationFailed, "Failed to accept invite") as refused:
            await invite_service.accept_invite(self.db, token=token, user=tunde)
        self.assertIsInstance(refused.exception.__cause__, IntegrityError)
        self.assertEqual(await self.harbour_roles(tunde_id), [])

    async def test_a_database_failure_fails_and_keeps_the_original_error(self, *_):
        tunde = await self.user("tunde@example.com")
        tunde_id = tunde.id
        token = await self.invite("tunde@example.com")
        with patch.object(self.db, "commit", AsyncMock(side_effect=OperationalError("COMMIT", {}, Exception("gone")))), \
                self.assertRaisesRegex(OperationFailed, "Failed to accept invite") as failed:
            await invite_service.accept_invite(self.db, token=token, user=tunde)
        self.assertIsInstance(failed.exception.__cause__, OperationalError)
        self.assertEqual(await self.harbour_roles(tunde_id), [])

    async def test_a_clinic_admin_who_is_a_dso_manager_may_invite_a_manager(self, *_):
        # Was: her DSO manager role limited her to staff in the clinic she runs as admin.
        await self.invite("tunde@example.com", role="manager")
        [invite] = await self.all_rows(MemberInvite)
        self.assertEqual(invite.role, RoleType.MANAGER)

    async def test_a_clinic_manager_may_still_invite_only_staff(self, *_):
        tunde = await self.user("tunde@example.com")
        tunde_id = tunde.id
        await self.membership(tunde, RoleType.MANAGER, clinic=self.harbour)
        with self.assertRaisesRegex(PermissionDenied, "Manger can only invite staff"):
            await self.invite("new@example.com", role="manager", by=tunde)
        await self.invite("new@example.com", role="staff", by=tunde)


class WorkspaceServiceTests(ServiceTestCase):
    async def test_dsos_come_first_and_owned_standalone_clinics_are_listed(self):
        owner = await self.user("owner@example.com")
        await self.dso(owner, name="Zeta Group")
        await self.clinic(owner, name="Alpha Dental")

        result = await build_my_workspaces(self.db, user=owner)
        self.assertEqual(result["workspace_count"], 2)
        self.assertEqual([(item.scope_type, item.access_source) for item in result["workspaces"]],
                         [("dso", "owner"), ("clinic", "owner")])
        self.assertIsNone(result["default_workspace"])
        self.assertEqual(result["full_name"], "owner")

    async def test_a_single_clinic_membership_becomes_the_default_workspace(self):
        owner, staff = await self.user("owner@example.com"), await self.user("staff@example.com")
        dso = await self.dso(owner)
        clinic = await self.clinic(owner, dso=dso)
        await self.membership(staff, RoleType.STAFF, clinic=clinic)

        result = await build_my_workspaces(self.db, user=staff)
        [item] = result["workspaces"]
        self.assertEqual((item.access_source, item.role, item.dso_name), ("clinic_assignment", "staff", dso.name))
        self.assertEqual((result["default_workspace"].scope_type, result["default_workspace"].clinic_id),
                         ("clinic", clinic.id))


class WalletAccessThenServiceTests(ServiceTestCase):
    """Endpoints run the wallet access check, then a service, on one session."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from app.models.entities import Wallet, WalletStatus, WalletType
        wallet = Wallet(id=uuid4(), clinic_id=uuid4(), wallet_type=WalletType.CLINIC, name="Harbour",
                        status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0)
        self.db.add(wallet)
        await self.db.commit()
        self.wallet_id = wallet.id
        self.db.expunge_all()

    async def test_the_access_check_loads_the_whole_wallet(self):
        # Regression: the check once loaded only some columns; a service's refresh() of that same
        # wallet then reloaded only those, and reading another failed with MissingGreenlet on Render.
        from sqlalchemy import inspect
        from app.security.wallet_access import get_wallet_for_access_check
        checked = await get_wallet_for_access_check(db=self.db, wallet_id=self.wallet_id)
        await self.db.refresh(checked)
        self.assertEqual(inspect(checked).unloaded, set())
        self.assertEqual((checked.currency, checked.name), ("USD", "Harbour"))  # readable without a lazy load


class AuthenticationServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.user = Users(id=uuid4(), full_name="owner", email="owner@example.com", password=hashpassword("correct horse"))
        self.db.add(self.user)
        await self.db.commit()
        prefix = "app.services.auth.authentication."
        self.attempts = patch(prefix + "get_redis_attempts", AsyncMock(return_value=0))
        self.clear = patch(prefix + "clear_attempts_with_key", AsyncMock())
        self.increment = patch("app.services.auth.login_attempts.increment_attempts_with_key", AsyncMock(return_value=1))
        self.attempts_mock, self.clear_mock, self.increment_mock = self.attempts.start(), self.clear.start(), self.increment.start()

    async def asyncTearDown(self):
        patch.stopall()
        await close_local_session(self.db, self.engine)

    async def login(self, password, email=" Owner@Example.com "):
        return await authenticate_with_password(self.db, email=email, password=password, client_ip="127.0.0.1")

    async def test_correct_password_returns_the_user_and_clears_failed_attempts(self):
        self.assertEqual((await self.login("correct horse")).id, self.user.id)
        self.clear_mock.assert_awaited_once()
        self.increment_mock.assert_not_awaited()

    async def test_wrong_password_and_unknown_email_count_as_failures(self):
        for email in ("owner@example.com", "nobody@example.com"):
            with self.subTest(email=email), self.assertRaisesRegex(AuthenticationFailed, "Invalid Email or Password"):
                await self.login("wrong", email=email)
        self.assertEqual(self.increment_mock.await_count, 2)
        self.increment_mock.return_value = 5
        with self.assertRaises(TooManyRequests):
            await self.login("wrong")

    async def test_deactivated_account_is_refused_even_with_the_right_password(self):
        self.user.is_active = False
        await self.db.commit()
        with self.assertRaisesRegex(AuthenticationFailed, "Account is deactivated"):
            await self.login("correct horse")
        self.clear_mock.assert_not_awaited()

    async def test_password_check_runs_in_a_worker_thread(self):
        calls = []
        with patch("app.services.auth.authentication.verify_password", record_thread(calls, result=True)):
            await self.login("correct horse")
        self.assertEqual(calls, ["worker thread"])

    async def test_lockout_is_checked_before_the_database(self):
        self.attempts_mock.return_value = 5
        with patch.object(self.db, "scalar") as query, self.assertRaises(TooManyRequests):
            await self.login("correct horse")
        query.assert_not_called()

    async def test_google_login_needs_a_registered_active_account(self):
        with self.assertRaisesRegex(NotFound, "No Google account found"):
            await authenticate_with_google(self.db, google_user={"sub": "google-1", "email": "owner@example.com"})
        self.user.google_sub = "google-1"
        await self.db.commit()
        user = await authenticate_with_google(self.db, google_user={"sub": "google-1", "email": "x"})
        self.assertEqual(user.id, self.user.id)


class AppClientTestCase(unittest.TestCase):
    """The real application with a mocked database session and rate limiter."""

    def setUp(self):
        from main import app
        from app.infrastructure.database import get_db
        from app.security.oauth2 import get_current_user
        self.app, self.db = app, fake_async_session()
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid4(), email="new@example.com")
        self.rate_limit = patch("app.infrastructure.middleware.async_redis", SimpleNamespace(eval=AsyncMock(return_value=1)))
        self.rate_limit.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.app.dependency_overrides.clear()
        self.rate_limit.stop()


class HttpTranslationTests(AppClientTestCase):
    """Service errors reach the client with the same status and body as before."""

    def test_unknown_invite_token_is_404_with_detail(self):
        self.db.scalar.return_value = None
        response = self.client.post("/invites/accept", json={"token": "unknown"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Invalid invite token"})

    def test_failed_login_is_401_with_detail(self):
        self.db.scalar.return_value = None
        redis = SimpleNamespace(get=AsyncMock(return_value=None), eval=AsyncMock(return_value=1))
        with patch("app.services.auth.login_attempts.async_redis", redis):
            response = self.client.post("/login", json={"email": "nobody@example.com", "password": "wrong-password"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "Invalid Email or Password "})


class PasswordHashingOffEventLoopTests(AppClientTestCase):
    """bcrypt costs ~0.25 s of CPU; on the event loop it would freeze every other request."""

    def test_sign_up_hashes_the_password_in_a_worker_thread(self):
        calls = []
        self.db.scalar.return_value = None
        with patch("app.services.signup.hashpassword", record_thread(calls, result="hashed")), \
             patch("app.infrastructure.line_queue.ring_account_emails", AsyncMock()):
            response = self.client.post("/register", json={"full_name": "New Person", "email": "new@example.com",
                                                           "password": "long-enough-password"})
        self.assertEqual(response.status_code, 202, response.text)  # a code was emailed; no account yet
        self.assertEqual(calls, ["worker thread"])


if __name__ == "__main__":
    unittest.main()
