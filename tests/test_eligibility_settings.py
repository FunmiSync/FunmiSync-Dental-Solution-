"""Eligibility settings (eligibility, step 4): services.eligibility.settings and .notices, and
their routes (controllers.workspaces.eligibility_settings).

- Switching on: the clinic's NPI, read from the national registry, and its admin's permission,
  kept for good. Only the admin; nothing is saved when anything is wrong.
- Changing the NPI asks for permission again; switching off keeps everything.
- How checks run, and who hears about a visit that needs fixing.
- The bell: one notice per visit, naming no patient, taken out when the visit is fixed.
- The morning email: only on a morning with something to fix, once, naming nobody.
- A person chooses which insurer one of the clinic's carriers is, and the visits that waited on
  that are checked.

SQLite, a fake dental system, a fake insurer list, a fake insurer and a fake registry. No request
leaves this machine. December 2026: the 17th is a Thursday, the 18th a Friday, the 21st a Monday.
"""
from contextlib import asynccontextmanager
import inspect
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import delete, select, update

from app.config import settings as app_config
from app.controllers.workspaces import eligibility_settings as routes
from app.domain import agreements as docs
from app.domain import eligibility as rule
from app.domain import insurers as insurer_rule
from app.domain.eligibility import CoverageLine, InsurerAnswer, Rejection, Span
from app.domain.errors import ProviderUnavailable, UnexpectedAnswer
from app.domain.insurers import Payer
from app.domain.npi import INDIVIDUAL, ORGANISATION, Registered
from app.emails import messages
from app.infrastructure import database, line_queue
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.infrastructure.workers import appointments as sweep_worker
from app.integrations.practice.ports import InsuranceCarrier
from app.integrations.practice.registry import practice_system_name
from app.models.entities import (
    Audit_logs, AuditRowsAreFinal, ClinicEligibility, ClinicInsurer, EligibilityCheck, EligibilityPermission,
    OutboundEmail, RegisteredClinics, RoleAssignment, RoleType, ScopeType, UserNotification, Users,
)
from app.schemas.api import (
    clinic_insurers_out, eligibility_npi_in, eligibility_settings_in, eligibility_settings_out,
    eligibility_switch_on_in, insurer_choice_in, insurer_chosen_out, npi_lookup_out,
)
from app.security.encryption import decode_json_secret
from app.services import notification_service
from app.services.agreements import Seen
from app.services.eligibility import checks, insurers, notices, settings
from app.services.errors import Conflict, InvalidRequest, NotFound, OperationFailed, PermissionDenied
from clinic_rows import connections
from test_eligibility_checks import (
    FRIDAY, MEMBER_NOT_FOUND, MONDAY, NOT_ANSWERING, NOW, THURSDAY, WithChecks, active, at, ident, utc,
)
from test_eligibility_insurance import CIGNA, DELTA_CA, GUARDIAN, METLIFE, NPI, coverage, person

OTHER_NPI = "1234567893"
SUNRISE = Registered(NPI, "SUNRISE DENTAL PLLC", ORGANISATION, True, "Dentist, General Practice", "1 MAIN ST, OCEANSIDE, NY")
DR_ROE = Registered(OTHER_NPI, "RICHARD ROE, dds", INDIVIDUAL, True, "Dentist, Endodontics", "")
TERMS = docs.ELIGIBILITY_TERMS_VERSION
BROWSER = Seen(ip_address="203.0.113.9", user_agent="Firefox 140")
INACTIVE = InsurerAnswer(reference="ec_inactive", lines=(CoverageLine(rule.INACTIVE, service="35", dental=True),))
PENDING = InsurerAnswer(reference="ec_pending", lines=(CoverageLine(rule.PENDING, service="35", dental=True),))
WRONG_ID = InsurerAnswer(reference="ec_72", rejections=(Rejection("72", rule.AT_SUBSCRIBER),))
TUESDAY = date(2026, 12, 22)


class FakeRegistry:
    """Stands for the national NPI registry: answers from what it was given, and keeps what it was asked."""
    name = "fake"

    def __init__(self):
        self.records = {NPI: SUNRISE, OTHER_NPI: DR_ROE}
        self.asked, self.waited = [], []
        self.error = None
        self.during = None  # run while the registry is being asked

    async def find(self, npi, *, waiting=False):
        self.asked.append(npi)
        self.waited.append(waiting)
        if self.during is not None:
            await self.during()
        if self.error is not None:
            raise self.error
        return self.records.get(npi)


class Searched:
    """The fake insurer list, with something run while it is being searched."""
    name = "fake"

    def __init__(self, inner):
        self.inner, self.during = inner, None

    async def find_payers(self, query, *, waiting=False):
        if self.during is not None:
            await self.during()
        return await self.inner.find_payers(query, waiting=waiting)


def request():
    return SimpleNamespace(client=SimpleNamespace(host="203.0.113.9"), headers={"user-agent": "Firefox 140"})


class WithATeam(WithChecks):
    """Sunrise with its team: Ada its admin, Bola a manager, Chi staff; its owner registered it.
    Eligibility is on, as WithChecks leaves it, unless a test starts from a clinic that never had it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.registry = FakeRegistry()
        self.searched = Searched(self.list)
        self.bola = Users(id=uuid4(), full_name="Bola", email="bola@clinic.example", password="x")
        self.chi = Users(id=uuid4(), full_name="Chi", email="chi@clinic.example", password="x")
        self.db.add_all([self.bola, self.chi])
        await self.db.flush()
        for user, role in ((self.ada, RoleType.ADMIN), (self.bola, RoleType.MANAGER), (self.chi, RoleType.STAFF)):
            self.db.add(RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.CLINIC, role=role,
                                       clinic_id=self.clinic.id, is_active=True))
        await self.db.commit()
        self.rung = AsyncMock()
        for active_patch in (patch.object(settings, "npi_registry", lambda: self.registry),
                             patch.object(settings, "payer_directory", lambda: self.searched),
                             patch.object(line_queue, "ring_eligibility_checks", self.rung)):
            active_patch.start()
            self.addCleanup(active_patch.stop)

    async def never_switched_on(self):
        await self.db.execute(delete(ClinicEligibility).where(ClinicEligibility.clinic_id == self.clinic.id))
        await self.db.commit()
        self.db.expunge_all()
        self.clinic = await self.db.get(RegisteredClinics, self.clinic_id)

    @property
    def clinic_id(self):
        return ident(self.clinic)

    async def chosen(self, clinic_id=None) -> ClinicEligibility | None:
        return await self.db.scalar(select(ClinicEligibility)
                                    .where(ClinicEligibility.clinic_id == (clinic_id or self.clinic_id))
                                    .execution_options(populate_existing=True))

    async def permissions(self) -> list[EligibilityPermission]:
        return list((await self.db.scalars(select(EligibilityPermission).order_by(EligibilityPermission.given_at))).all())

    async def log(self) -> list[tuple]:
        """The clinic's audit log, oldest first: (who, action, summary, result)."""
        rows = (await self.db.scalars(select(Audit_logs).where(Audit_logs.clinic_id == self.clinic_id)
                                      .order_by(Audit_logs.created_at))).all()
        return [(row.actor_name, row.action, row.summary, row.status) for row in rows]

    async def bell(self, user=None) -> list[UserNotification]:
        rows = select(UserNotification).where(UserNotification.kind == notices.KIND).order_by(UserNotification.user_id)
        if user is not None:
            rows = rows.where(UserNotification.user_id == ident(user))
        return list((await self.db.scalars(rows.execution_options(populate_existing=True))).all())

    def permission(self, clinic_id=None, *, terms=TERMS, given_at=NOW, **fields) -> EligibilityPermission:
        """Permission another admin, Dayo, gave."""
        return EligibilityPermission(**{
            "id": uuid4(), "clinic_id": clinic_id or self.clinic_id, "clinic_name": "Sunrise", "npi": NPI,
            "npi_name": "SUNRISE DENTAL PLLC", "npi_kind": ORGANISATION, "terms_version": terms, "user_id": uuid4(),
            "signer_name": "Dayo", "signer_email": "dayo@clinic.example", "signer_role": "Admin", "given_at": given_at,
            **fields})

    async def switch_on(self, by=None, npi=NPI, terms=TERMS, **more):
        return await settings.switch_on(self.db, self.clinic, by=by or self.ada, npi=npi, terms_version=terms,
                                        seen=BROWSER, **more)


# ------------------------------------------------------------------ the page

class ThePageTests(WithATeam):
    async def test_a_clinic_that_never_switched_on_sees_what_it_would_start_with(self):
        await self.never_switched_on()
        page = eligibility_settings_out(**await settings.page(self.db, self.clinic, viewer=self.ada))
        self.assertEqual((page.available, page.enabled, page.npi, page.registered, page.permission), (True, False, None, None, None))
        self.assertEqual((page.automatic, page.check_hour, page.check_hours, page.bell, page.morning_email),
                         (True, 7, [6, 7, 8], True, False))
        self.assertEqual((page.terms_version, page.insurers_to_choose), ("1", 0))
        self.assertTrue(page.dental_system)

    async def test_the_whole_team_sees_it_and_each_is_told_what_they_may_do(self):
        may = {}
        for user in (self.ada, self.bola, self.chi):
            page = await routes.get_eligibility_settings(self.clinic_id, current_user=user, db=self.db)
            may[user.full_name] = (page["can_switch"], page["can_edit"])
        self.assertEqual(may, {"Ada": (True, True), "Bola": (False, True), "Chi": (False, False)})

    async def test_nobody_outside_the_clinics_team_opens_it(self):
        stranger = Users(id=uuid4(), full_name="Stranger", email="stranger@else.example", password="x")
        self.db.add(stranger)
        await self.db.commit()
        with self.assertRaises(HTTPException) as refused:
            await routes.get_eligibility_settings(self.clinic_id, current_user=stranger, db=self.db)
        self.assertEqual(refused.exception.status_code, 403)

    async def test_a_dental_system_fumisync_cannot_read_insurance_from_says_so(self):
        with patch.object(settings, "reads_insurance", lambda provider: False):
            page = await settings.page(self.db, self.clinic, viewer=self.ada)
        self.assertFalse(page["available"])

    async def test_it_counts_the_insurers_still_waiting_for_a_choice(self):
        for ref, state in (("1", insurer_rule.MATCHED), ("2", insurer_rule.TO_CHOOSE), ("3", insurer_rule.NOT_FOUND)):
            matched = state == insurer_rule.MATCHED
            self.db.add(ClinicInsurer(id=uuid4(), clinic_id=self.clinic_id, carrier_ref=ref, carrier_name=f"Carrier {ref}",
                                      state=state, looked_at=NOW, payer_ref="KNDAF" if matched else None,
                                      payer_id="10134" if matched else None))
        other = await self.another_clinic()
        self.db.add(ClinicInsurer(id=uuid4(), clinic_id=other.id, carrier_ref="9", carrier_name="Elsewhere",
                                  state=insurer_rule.TO_CHOOSE, looked_at=NOW))
        await self.db.commit()
        self.assertEqual((await settings.page(self.db, self.clinic, viewer=self.chi))["insurers_to_choose"], 2)


class LookingUpAnNpiTests(WithATeam):
    async def look_up(self, npi=NPI, user=None):
        return npi_lookup_out(**await routes.look_up_npi(self.clinic_id, npi, current_user=user or self.ada, db=self.db))

    async def test_the_registrys_record_is_shown_before_anything_is_allowed(self):
        found = await self.look_up()
        self.assertEqual((found.npi, found.found, found.active, found.name, found.kind, found.speciality, found.address),
                         (NPI, True, True, "SUNRISE DENTAL PLLC", "organisation", "Dentist, General Practice",
                          "1 MAIN ST, OCEANSIDE, NY"))
        self.assertFalse(found.permission_on_record)
        self.assertEqual((self.registry.asked, self.registry.waited), ([NPI], [True]))  # a person is waiting
        self.assertEqual(await self.permissions(), [])                                   # looking allows nothing

    async def test_a_dentists_own_number_and_empty_details_read_as_they_are(self):
        found = await self.look_up(f" {OTHER_NPI} ")
        self.assertEqual((found.npi, found.name, found.kind, found.address), (OTHER_NPI, "RICHARD ROE, dds", "individual", None))

    async def test_a_number_the_registry_does_not_hold_or_holds_as_deactivated_says_so(self):
        self.registry.records = {NPI: Registered(NPI, "SUNRISE DENTAL PLLC", ORGANISATION, active=False)}
        gone, unknown = await self.look_up(NPI), await self.look_up(OTHER_NPI)
        self.assertEqual((gone.found, gone.active, gone.name), (True, False, "SUNRISE DENTAL PLLC"))
        self.assertEqual((unknown.found, unknown.active, unknown.name, unknown.kind), (False, False, None, None))

    async def test_a_number_that_is_no_npi_is_refused_before_the_registry_is_asked(self):
        for npi in ("1234567890", "12345", "abcdefghij"):
            with self.subTest(npi=npi):
                with self.assertRaises(InvalidRequest) as refused:
                    await self.look_up(npi)
                self.assertEqual(refused.exception.detail, settings.NOT_AN_NPI)
        self.assertEqual(self.registry.asked, [])

    async def test_a_registry_that_cannot_be_reached_says_so_in_plain_words(self):
        for trouble in (ProviderUnavailable("down"), CircuitBreakerOpenError("open"), UnexpectedAnswer("?")):
            with self.subTest(trouble=type(trouble).__name__):
                self.registry.error = trouble
                with self.assertRaises(OperationFailed) as failed:
                    await self.look_up()
                self.assertEqual(failed.exception.detail, settings.REGISTRY_DOWN)

    async def test_it_says_when_the_clinic_already_allowed_the_number(self):
        await self.never_switched_on()
        await self.switch_on()
        self.assertTrue((await self.look_up(NPI)).permission_on_record)
        self.assertFalse((await self.look_up(OTHER_NPI)).permission_on_record)

    async def test_the_registry_is_asked_outside_any_transaction_and_staff_cannot_ask(self):
        states = []

        async def note():
            states.append(self.db.in_transaction())
        self.registry.during = note
        await self.look_up(user=self.bola)  # a manager may look
        self.assertEqual(states, [False])
        with self.assertRaises(HTTPException) as refused:
            await self.look_up(user=self.chi)
        self.assertEqual(refused.exception.status_code, 403)
        self.assertEqual(len(self.registry.asked), 1)


# ------------------------------------------------------------------ switching on

class SwitchingOnTests(WithATeam):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.never_switched_on()

    async def nothing_saved(self):
        self.assertIsNone(await self.chosen())
        self.assertEqual((await self.permissions(), await self.log()), ([], []))

    async def test_the_admin_switches_on_with_the_clinics_npi_and_their_permission(self):
        before = datetime.now(timezone.utc)
        page = eligibility_settings_out(**await routes.switch_eligibility_on(
            self.clinic_id, eligibility_switch_on_in(npi=f" {NPI} ", terms_version="1"), request(), current_user=self.ada,
            db=self.db))
        chosen = await self.chosen()
        self.assertEqual((chosen.enabled, chosen.npi, chosen.automatic, chosen.check_hour, chosen.bell,
                          chosen.morning_email, chosen.write_back), (True, NPI, True, 7, True, False, True))
        [permission] = await self.permissions()
        self.assertEqual((permission.clinic_id, permission.clinic_name, permission.npi, permission.terms_version),
                         (self.clinic_id, "Sunrise", NPI, "1"))
        self.assertEqual((permission.npi_name, permission.npi_kind, permission.npi_speciality, permission.npi_address),
                         ("SUNRISE DENTAL PLLC", "organisation", "Dentist, General Practice", "1 MAIN ST, OCEANSIDE, NY"))
        self.assertEqual((permission.user_id, permission.signer_name, permission.signer_email, permission.signer_role),
                         (ident(self.ada), "Ada", "ada@clinic.example", "Admin"))
        self.assertEqual((permission.ip_address, permission.user_agent), ("203.0.113.9", "Firefox 140"))
        self.assertGreaterEqual(utc(permission.given_at), before)
        self.assertEqual(await self.log(), [(
            "Ada", "eligibility_switched_on",
            f"Switched insurance eligibility checks on under NPI {NPI} (SUNRISE DENTAL PLLC); FumiSync checks each "
            "visit by itself", "success")])
        self.assertEqual((page.enabled, page.npi, page.automatic), (True, NPI, True))
        self.assertEqual((page.registered.name, page.registered.kind, page.registered.address),
                         ("SUNRISE DENTAL PLLC", "organisation", "1 MAIN ST, OCEANSIDE, NY"))
        self.assertEqual((page.permission.given_by, page.permission.role, page.permission.npi, page.permission.npi_name,
                          page.permission.terms_version), ("Ada", "Admin", NPI, "SUNRISE DENTAL PLLC", "1"))
        self.assertEqual((self.registry.asked, self.registry.waited), ([NPI], [True]))

    async def test_by_hand_only_is_saved_as_chosen(self):
        await routes.switch_eligibility_on(
            self.clinic_id, eligibility_switch_on_in(npi=NPI, automatic=False, terms_version="1"), request(),
            current_user=self.ada, db=self.db)
        self.assertEqual(((await self.chosen()).automatic, (await self.log())[0][2].rsplit("; ", 1)[1]),
                         (False, "checks run by hand only"))

    async def test_a_dentists_own_number_with_no_address_is_kept_as_it_was_shown(self):
        await self.switch_on(npi=OTHER_NPI)
        [permission] = await self.permissions()
        self.assertEqual((permission.npi_name, permission.npi_kind, permission.npi_address),
                         ("RICHARD ROE, dds", "individual", None))

    async def test_only_the_clinics_admin_switches_on(self):
        with self.assertRaises(PermissionDenied) as refused:     # a manager passes the settings page's own rule
            await routes.switch_eligibility_on(self.clinic_id, eligibility_switch_on_in(npi=NPI, terms_version="1"),
                                               request(), current_user=self.bola, db=self.db)
        self.assertEqual(refused.exception.detail, "Only an admin of Sunrise can switch eligibility on.")
        with self.assertRaises(HTTPException) as staff:
            await routes.switch_eligibility_on(self.clinic_id, eligibility_switch_on_in(npi=NPI, terms_version="1"),
                                               request(), current_user=self.chi, db=self.db)
        self.assertEqual(staff.exception.status_code, 403)
        self.assertEqual(self.registry.asked, [])
        await self.nothing_saved()

    async def test_an_admin_of_another_clinic_is_no_admin_here(self):
        other = await self.another_clinic()
        self.db.add(RoleAssignment(id=uuid4(), user_id=ident(self.bola), scope_type=ScopeType.CLINIC,
                                   role=RoleType.ADMIN, clinic_id=other.id, is_active=True))
        left = await self.db.scalar(select(RoleAssignment).where(RoleAssignment.user_id == ident(self.ada)))
        left.is_active = False  # and an admin who left is one no longer
        await self.db.commit()
        for user in (self.bola, self.ada):
            with self.assertRaises(PermissionDenied):
                await self.switch_on(by=user)
        await self.nothing_saved()

    async def test_a_number_that_is_no_npi_is_refused_before_anything_is_asked(self):
        for npi in ("1999999985", "", "199999998"):
            with self.subTest(npi=npi):
                with self.assertRaises(InvalidRequest) as refused:
                    await self.switch_on(npi=npi)
                self.assertEqual(refused.exception.detail, settings.NOT_AN_NPI)
        self.assertEqual(self.registry.asked, [])
        await self.nothing_saved()

    async def test_nothing_is_switched_on_without_the_admins_permission_on_the_current_terms(self):
        cases = {"no tick": (None, settings.PERMISSION_NEEDED), "blank": ("  ", settings.PERMISSION_NEEDED),
                 "older terms": ("0", settings.TERMS_UPDATED), "newer terms": ("2", settings.TERMS_UPDATED)}
        for name, (terms, words) in cases.items():
            with self.subTest(name):
                with self.assertRaises(Conflict) as refused:
                    await self.switch_on(terms=terms)
                self.assertEqual(refused.exception.detail, words)
        self.assertEqual(self.registry.asked, [])
        await self.nothing_saved()

    async def test_a_number_the_registry_does_not_hold_or_holds_as_deactivated_is_refused(self):
        self.registry.records = {OTHER_NPI: Registered(OTHER_NPI, "RICHARD ROE", INDIVIDUAL, active=False)}
        for npi, words in ((NPI, settings.NO_SUCH_NPI), (OTHER_NPI, settings.DEACTIVATED)):
            with self.subTest(npi=npi):
                with self.assertRaises(InvalidRequest) as refused:
                    await self.switch_on(npi=npi)
                self.assertEqual(refused.exception.detail, words)
        await self.nothing_saved()

    async def test_a_registry_that_cannot_be_reached_switches_nothing_on(self):
        for trouble in (ProviderUnavailable("down"), CircuitBreakerOpenError("open")):
            with self.subTest(trouble=type(trouble).__name__):
                self.registry.error = trouble
                with self.assertRaises(OperationFailed) as failed:
                    await self.switch_on()
                self.assertEqual(failed.exception.detail, settings.REGISTRY_DOWN)
        await self.nothing_saved()

    async def test_the_registry_is_asked_outside_any_transaction(self):
        states = []

        async def note():
            states.append(self.db.in_transaction())
        self.registry.during = note
        await self.switch_on()
        self.assertEqual(states, [False])

    async def test_a_clinic_switched_off_by_its_dso_cannot_switch_eligibility_on(self):
        self.clinic.is_disabled = True
        await self.db.commit()
        with self.assertRaises(PermissionDenied):
            await self.switch_on()
        self.assertEqual(self.registry.asked, [])
        await self.nothing_saved()

    async def test_a_clinic_switched_off_while_the_registry_is_read_is_not_switched_on(self):
        async def dso_switches_it_off():
            clinic = await self.db.get(RegisteredClinics, self.clinic_id)
            clinic.is_disabled = True
            await self.db.commit()
        self.registry.during = dso_switches_it_off
        with self.assertRaises(PermissionDenied):
            await self.switch_on()
        await self.nothing_saved()

    async def test_a_dental_system_insurance_cannot_be_read_from_cannot_be_switched_on(self):
        with patch.object(settings, "reads_insurance", lambda provider: False):
            with self.assertRaises(Conflict) as refused:
                await self.switch_on()
        self.assertIn("cannot read insurance from", refused.exception.detail)
        self.assertEqual(self.registry.asked, [])
        await self.nothing_saved()

    async def test_a_second_press_changes_nothing(self):
        await self.switch_on()
        page = await self.switch_on(terms=None, automatic=False)   # the same number: already on
        self.assertEqual((page["enabled"], page["automatic"]), (True, True))
        self.assertEqual((len(await self.permissions()), len(await self.log()), self.registry.asked), (1, 1, [NPI]))

    async def test_a_clinic_already_on_under_another_number_is_told_to_change_the_npi(self):
        await self.switch_on()
        with self.assertRaises(Conflict) as refused:
            await self.switch_on(npi=OTHER_NPI)
        self.assertEqual(refused.exception.detail, settings.ALREADY_ON)
        self.assertEqual(((await self.chosen()).npi, len(await self.permissions())), (NPI, 1))
        self.assertEqual(self.registry.asked, [NPI])   # refused before the other number is looked up

    async def test_the_same_press_sent_twice_switches_on_once(self):
        # The first press is saved while the second is still reading the registry.
        async def the_first_press_is_saved():
            self.db.add(ClinicEligibility(id=uuid4(), clinic_id=self.clinic_id, enabled=True, automatic=True, npi=NPI))
            self.db.add(self.permission(signer_name="Ada"))
            await self.db.commit()
        self.registry.during = the_first_press_is_saved
        page = await self.switch_on(automatic=False)
        self.assertEqual((page["enabled"], page["automatic"], len(await self.permissions()), await self.log()),
                         (True, True, 1, []))

    async def test_switched_on_under_another_number_while_the_registry_is_read_is_refused(self):
        async def another_admin_switches_on():
            self.db.add(ClinicEligibility(id=uuid4(), clinic_id=self.clinic_id, enabled=True, automatic=True, npi=OTHER_NPI))
            await self.db.commit()
        self.registry.during = another_admin_switches_on
        with self.assertRaises(Conflict) as refused:
            await self.switch_on()
        self.assertEqual(refused.exception.detail, settings.ALREADY_ON)
        await self.db.rollback()
        self.assertEqual(((await self.chosen()).npi, await self.permissions(), await self.log()), (OTHER_NPI, [], []))

    async def test_permission_another_admin_gave_meanwhile_is_not_kept_twice(self):
        async def another_admin_allows_it():
            self.db.add(self.permission())
            await self.db.commit()
        self.registry.during = another_admin_allows_it
        page = await self.switch_on()
        [permission] = await self.permissions()
        self.assertEqual((permission.signer_name, page["permission"]["given_by"], page["enabled"]), ("Dayo", "Dayo", True))

    async def test_another_clinics_permission_for_the_same_number_is_not_this_clinics(self):
        other = await self.another_clinic()
        self.db.add(self.permission(other.id, clinic_name="Harbour 1", given_at=datetime(2030, 1, 1, tzinfo=timezone.utc)))
        await self.db.commit()
        with self.assertRaises(Conflict) as refused:
            await self.switch_on(terms=None)
        self.assertEqual(refused.exception.detail, settings.PERMISSION_NEEDED)
        page = await self.switch_on()
        self.assertEqual(sorted(row.signer_name for row in await self.permissions()), ["Ada", "Dayo"])
        self.assertEqual(page["permission"]["given_by"], "Ada")   # the page shows this clinic's own

    async def test_permission_on_older_terms_is_asked_again_and_the_page_shows_the_newest(self):
        self.db.add(self.permission(terms="0", given_at=datetime(2026, 1, 5, tzinfo=timezone.utc)))
        await self.db.commit()
        with self.assertRaises(Conflict) as refused:
            await self.switch_on(terms=None)
        self.assertEqual(refused.exception.detail, settings.PERMISSION_NEEDED)
        self.assertFalse((await settings.look_up_npi(self.db, self.clinic, NPI))["permission_on_record"])
        page = await self.switch_on()
        self.assertEqual([(row.signer_name, row.terms_version) for row in await self.permissions()],
                         [("Dayo", "0"), ("Ada", "1")])
        self.assertEqual((page["permission"]["given_by"], page["permission"]["terms_version"]), ("Ada", "1"))

    async def test_two_admins_saving_at_the_very_same_moment_one_is_told_to_try_again(self):
        # The other admin's permission is saved after this one looked for it, before this one's is.
        self.db.add(self.permission())
        await self.db.commit()
        with patch.object(settings, "_allowed", AsyncMock(return_value=None)):
            with self.assertRaises(Conflict) as refused:
                await self.switch_on()
        self.assertEqual(refused.exception.detail, settings.CHANGED_MEANWHILE)
        self.assertIsNone(await self.chosen())                       # nothing of this one's is half saved
        self.assertEqual(([row.signer_name for row in await self.permissions()], await self.log()), (["Dayo"], []))


class SwitchingOffAndBackOnTests(WithATeam):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.never_switched_on()
        await self.switch_on()
        await settings.change(self.db, self.clinic, by=self.ada, check_hour=8, bell=False, morning_email=True)

    async def switch_off(self, by=None):
        return eligibility_settings_out(**await routes.switch_eligibility_off(self.clinic_id, current_user=by or self.ada,
                                                                              db=self.db))

    async def test_switching_off_keeps_the_number_the_choices_and_the_permission(self):
        page = await self.switch_off()
        chosen = await self.chosen()
        self.assertEqual((chosen.enabled, chosen.npi, chosen.check_hour, chosen.bell, chosen.morning_email),
                         (False, NPI, 8, False, True))
        self.assertEqual((page.enabled, page.npi, page.permission.given_by, page.registered.name),
                         (False, NPI, "Ada", "SUNRISE DENTAL PLLC"))
        self.assertEqual(len(await self.permissions()), 1)
        self.assertEqual((await self.log())[-1], ("Ada", "eligibility_switched_off",
                                                  "Switched insurance eligibility checks off", "success"))

    async def test_only_the_admin_switches_off_and_a_second_press_changes_nothing(self):
        with self.assertRaises(PermissionDenied) as refused:
            await self.switch_off(by=self.bola)
        self.assertEqual(refused.exception.detail, "Only an admin of Sunrise can switch eligibility off.")
        self.assertTrue((await self.chosen()).enabled)
        await self.switch_off()
        await self.switch_off()
        self.assertEqual([row[1] for row in await self.log()].count("eligibility_switched_off"), 1)

    async def test_once_off_nothing_is_checked(self):
        visit = await self.visit(FRIDAY)
        waiting = await self.planned_check(visit)
        await self.switch_off()
        self.assertEqual(await self.plan(), 0)
        with self.assertRaises(Conflict) as refused:
            await checks.ask(self.db, self.clinic, ident(visit), by=ident(self.ada), now=NOW)
        self.assertEqual(refused.exception.detail, checks.NOT_ON)
        self.assertEqual(await self.run_check(waiting), "dropped")
        self.assertEqual(self.insurer.asked, [])

    async def test_switching_off_takes_the_clinics_visits_to_fix_out_of_the_bell(self):
        other = await self.another_clinic()
        self.db.add_all([
            UserNotification(id=uuid4(), user_id=ident(self.chi), kind=notices.KIND, clinic_id=self.clinic_id,
                             message="A visit needs fixing", subject_key=str(uuid4())),
            UserNotification(id=uuid4(), user_id=ident(self.chi), kind="booking_not_written", clinic_id=self.clinic_id,
                             message="A booking did not reach the dental system"),
            UserNotification(id=uuid4(), user_id=ident(self.chi), kind=notices.KIND, clinic_id=other.id,
                             message="Another clinic's", subject_key=str(uuid4()))])
        await self.db.commit()
        await self.switch_off()
        left = (await self.db.scalars(select(UserNotification.message).order_by(UserNotification.message))).all()
        self.assertEqual(left, ["A booking did not reach the dental system", "Another clinic's"])

    async def test_switching_back_on_asks_nothing_again_and_needs_no_registry(self):
        await self.switch_off()
        self.registry.error = ProviderUnavailable("down")
        page = await self.switch_on(terms=None, automatic=False)
        chosen = await self.chosen()
        self.assertEqual((chosen.enabled, chosen.npi, chosen.automatic, chosen.check_hour, chosen.bell), (True, NPI, False, 8, False))
        self.assertEqual((page["permission"]["given_by"], len(await self.permissions()), self.registry.asked),
                         ("Ada", 1, [NPI]))
        self.assertEqual((await self.log())[-1][2], f"Switched insurance eligibility checks on under NPI {NPI} "
                                                    "(SUNRISE DENTAL PLLC); checks run by hand only")

    async def test_switching_back_on_under_another_number_asks_for_permission_again(self):
        await self.switch_off()
        with self.assertRaises(Conflict) as refused:
            await self.switch_on(npi=OTHER_NPI, terms=None)
        self.assertEqual(refused.exception.detail, settings.PERMISSION_NEEDED)
        self.assertFalse((await self.chosen()).enabled)
        await self.switch_on(npi=OTHER_NPI)
        self.assertEqual(((await self.chosen()).npi, [row.npi for row in await self.permissions()]),
                         (OTHER_NPI, [NPI, OTHER_NPI]))


class ChangingTheNpiTests(WithATeam):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.never_switched_on()
        await self.switch_on()

    async def change_npi(self, npi=OTHER_NPI, terms=TERMS, by=None):
        return eligibility_settings_out(**await routes.change_eligibility_npi(
            self.clinic_id, eligibility_npi_in(npi=npi, terms_version=terms), request(), current_user=by or self.ada,
            db=self.db))

    async def test_another_number_asks_for_permission_again_and_both_are_kept(self):
        with self.assertRaises(Conflict) as refused:
            await self.change_npi(terms=None)
        self.assertEqual(refused.exception.detail, settings.PERMISSION_NEEDED)
        self.assertEqual((await self.chosen()).npi, NPI)
        page = await self.change_npi()
        self.assertEqual(((await self.chosen()).npi, page.npi, page.registered.name, page.permission.npi),
                         (OTHER_NPI, OTHER_NPI, "RICHARD ROE, dds", OTHER_NPI))
        self.assertEqual([(row.npi, row.npi_name, row.ip_address) for row in await self.permissions()],
                         [(NPI, "SUNRISE DENTAL PLLC", "203.0.113.9"), (OTHER_NPI, "RICHARD ROE, dds", "203.0.113.9")])
        self.assertEqual((await self.log())[-1], (
            "Ada", "eligibility_npi_changed",
            f"Changed the NPI for insurance eligibility checks from {NPI} to {OTHER_NPI} (RICHARD ROE, dds)", "success"))

    async def test_going_back_to_a_number_already_allowed_asks_nothing(self):
        await self.change_npi()
        self.registry.error = ProviderUnavailable("down")
        page = await self.change_npi(NPI, terms=None)
        self.assertEqual((page.npi, page.permission.npi_name, len(await self.permissions())), (NPI, "SUNRISE DENTAL PLLC", 2))

    async def test_the_same_number_changes_nothing(self):
        await self.change_npi(NPI, terms=None)
        with patch.object(docs, "ELIGIBILITY_TERMS_VERSION", "2"):   # nor on newer terms: nothing new is being allowed
            await self.change_npi(NPI, terms=None)
        self.assertEqual((len(await self.log()), self.registry.asked, len(await self.permissions())), (1, [NPI], 1))

    async def test_only_the_admin_changes_it_and_a_wrong_number_changes_nothing(self):
        with self.assertRaises(PermissionDenied) as refused:
            await self.change_npi(by=self.bola)
        self.assertEqual(refused.exception.detail, "Only an admin of Sunrise can change the NPI.")
        self.registry.records = {}
        for npi, kind in (("1234567890", InvalidRequest), (OTHER_NPI, InvalidRequest)):
            with self.assertRaises(kind):
                await self.change_npi(npi)
        self.assertEqual(((await self.chosen()).npi, len(await self.permissions()), len(await self.log())), (NPI, 1, 1))

    async def test_a_clinic_that_is_off_switches_on_instead(self):
        await settings.switch_off(self.db, self.clinic, by=self.ada)
        with self.assertRaises(Conflict) as refused:
            await self.change_npi()
        self.assertEqual(refused.exception.detail, checks.NOT_ON)

    async def test_eligibility_switched_off_while_the_registry_is_read_changes_nothing(self):
        async def switched_off_meanwhile():
            (await self.chosen()).enabled = False
            await self.db.commit()
        self.registry.during = switched_off_meanwhile
        with self.assertRaises(Conflict) as refused:
            await self.change_npi()
        self.assertEqual(refused.exception.detail, checks.NOT_ON)
        await self.db.rollback()
        self.assertEqual(((await self.chosen()).npi, len(await self.permissions()), len(await self.log())), (NPI, 1, 1))

    async def test_the_same_press_sent_twice_changes_the_number_once(self):
        async def the_first_press_is_saved():
            (await self.chosen()).npi = OTHER_NPI
            await self.db.commit()
        self.registry.during = the_first_press_is_saved
        page = await self.change_npi()
        self.assertEqual((page.npi, len(await self.permissions()), len(await self.log())), (OTHER_NPI, 1, 1))

    async def test_checks_are_asked_under_the_new_number(self):
        await self.change_npi()
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.asked_check(visit))
        self.assertEqual(self.insurer.asked[0].npi, OTHER_NPI)


class PermissionsAreFinalTests(WithATeam):
    async def test_a_permission_is_never_changed_or_deleted(self):
        await self.never_switched_on()
        await self.switch_on()
        [permission] = await self.permissions()
        permission.signer_name = "Somebody else"
        with self.assertRaises(AuditRowsAreFinal):
            await self.db.flush()
        await self.db.rollback()
        [permission] = await self.permissions()
        await self.db.delete(permission)
        with self.assertRaises(AuditRowsAreFinal):
            await self.db.flush()
        await self.db.rollback()
        self.assertEqual([row.signer_name for row in await self.permissions()], ["Ada"])


# ------------------------------------------------------------------ how checks run

class HowChecksRunTests(WithATeam):
    async def change(self, by=None, **fields):
        return eligibility_settings_out(**await routes.change_eligibility_settings(
            self.clinic_id, eligibility_settings_in(**fields), current_user=by or self.bola, db=self.db))

    async def kept(self):
        chosen = await self.chosen()
        return chosen.automatic, chosen.check_hour, chosen.bell, chosen.morning_email

    async def test_each_choice_changes_only_itself_and_the_log_says_what_changed(self):
        cases = [({"automatic": False}, (False, 7, True, False), "checks now run by hand only"),
                 ({"check_hour": 6}, (False, 6, True, False), "check time 7:00 AM to 6:00 AM"),
                 ({"bell": False}, (False, 6, False, False), "bell for the clinic team switched off"),
                 ({"morning_email": True}, (False, 6, False, True), "morning email switched on"),
                 ({"automatic": True}, (True, 6, False, True), "FumiSync checks each visit by itself again"),
                 ({"bell": True}, (True, 6, True, True), "bell for the clinic team switched on"),
                 ({"morning_email": False}, (True, 6, True, False), "morning email switched off")]
        for fields, expected, said in cases:
            with self.subTest(fields=fields):
                page = await self.change(**fields)
                self.assertEqual(await self.kept(), expected)
                self.assertEqual((page.automatic, page.check_hour, page.bell, page.morning_email), expected)
                self.assertEqual((await self.log())[-1], ("Bola", "eligibility_settings_changed",
                                                          f"Changed the eligibility settings: {said}", "success"))
        self.assertEqual(len(await self.log()), len(cases))

    async def test_several_at_once_are_one_line_of_the_log_and_what_is_as_it_was_is_not_named(self):
        await self.change(by=self.ada, automatic=True, check_hour=8, bell=False, morning_email=False)
        self.assertEqual(await self.log(), [("Ada", "eligibility_settings_changed",
                                             "Changed the eligibility settings: check time 7:00 AM to 8:00 AM; bell for "
                                             "the clinic team switched off", "success")])
        await self.change(check_hour=8, bell=False)   # nothing differs
        self.assertEqual(len(await self.log()), 1)

    async def test_staff_change_nothing_and_a_request_must_name_something(self):
        with self.assertRaises(HTTPException) as refused:
            await self.change(by=self.chi, bell=False)
        self.assertEqual(refused.exception.status_code, 403)
        with self.assertRaises(ValidationError):
            eligibility_settings_in()
        for hour in (5, 9, 19):
            with self.assertRaises(ValidationError):
                eligibility_settings_in(check_hour=hour)
            with self.assertRaises(InvalidRequest):
                await settings.change(self.db, self.clinic, by=self.ada, check_hour=hour)
        self.assertEqual((await self.kept(), await self.log()), ((True, 7, True, False), []))

    async def test_nothing_is_changed_while_eligibility_or_the_clinic_is_off(self):
        await settings.switch_off(self.db, self.clinic, by=self.ada)
        with self.assertRaises(Conflict) as refused:
            await self.change(bell=False)
        self.assertEqual(refused.exception.detail, checks.NOT_ON)
        self.clinic.is_disabled = True
        await self.db.commit()
        with self.assertRaises(PermissionDenied):
            await self.change(bell=False)
        self.assertTrue((await self.chosen()).bell)

    async def test_switching_the_bell_off_takes_the_visits_to_fix_out_of_it(self):
        visit = await self.visit(FRIDAY)
        self.insurer.usual = MEMBER_NOT_FOUND
        await self.run_check(await self.asked_check(visit))
        self.assertEqual(len(await self.bell()), 4)
        await self.change(check_hour=6)
        self.assertEqual(len(await self.bell()), 4)     # another choice leaves the bell alone
        await self.change(bell=False)
        self.assertEqual(await self.bell(), [])

    async def test_what_is_saved_decides_not_what_this_request_read_earlier(self):
        # The DSO switched the clinic off after this request read it: the clinic is read again, locked, before a save.
        await self.db.execute(update(RegisteredClinics).where(RegisteredClinics.id == self.clinic_id)
                              .values(is_disabled=True).execution_options(synchronize_session=False))
        self.assertFalse(self.clinic.is_disabled)
        with self.assertRaises(PermissionDenied):
            await settings.change(self.db, self.clinic, by=self.ada, bell=False)
        self.clinic.is_disabled = False     # as this request read it
        with self.assertRaises(PermissionDenied):
            await settings.switch_off(self.db, self.clinic, by=self.ada)
        chosen = await self.chosen()
        self.assertEqual((chosen.enabled, chosen.bell, await self.log()), (True, True, []))

    async def test_checks_by_hand_only_stops_fumisyncs_own(self):
        await self.visit(FRIDAY)
        await self.change(automatic=False)
        self.assertEqual(await self.plan(), 0)


# ------------------------------------------------------------------ the bell

class TheBellTests(WithATeam):
    async def checked(self, visit, answer=None, *, now=NOW):
        if answer is not None:
            self.insurer.usual = answer
        return await self.run_check(await self.asked_check(visit, now), now)

    async def test_a_visit_that_needs_fixing_rings_the_whole_team_once_and_names_no_patient(self):
        visit = await self.visit(FRIDAY, "08:30")
        await self.checked(visit, MEMBER_NOT_FOUND)
        rung = await self.bell()
        self.assertEqual(sorted(row.user_id for row in rung),
                         sorted([ident(self.ada), ident(self.bola), ident(self.chi), self.clinic.owner_id]))
        [message] = {row.message for row in rung}
        self.assertEqual(message, "A visit on 18 Dec 08:30 needs its insurance fixed before the patient arrives: Metlife "
                                  "Dental can't find this member. The Eligibility page shows which patient, and what to do.")
        for detail in ("Elephant", "88877788", "1984"):
            self.assertNotIn(detail, message)
        self.assertEqual({(row.kind, row.clinic_id, row.subject_key, row.dso_id, row.alert_id, row.read_at) for row in rung},
                         {("eligibility_to_fix", self.clinic_id, str(ident(visit)), None, None, None)})

    async def test_the_team_reads_it_in_the_bell_like_any_other_notice(self):
        await self.checked(await self.visit(FRIDAY), MEMBER_NOT_FOUND)
        page = await notification_service.list_notifications(self.db, user_id=ident(self.chi), unread_only=True, limit=10)
        [notice] = page.items
        self.assertEqual((notice.kind, notice.problem, notice.clinic_id, notice.clinic_name, page.unread),
                         ("eligibility_to_fix", "eligibility_to_fix", self.clinic_id, "Sunrise", 1))

    async def test_what_the_insurer_says_decides_whether_the_team_is_told(self):
        ended = active(end=date(2026, 11, 30))
        cases = {"covered": (active(), None), "member not found": (MEMBER_NOT_FOUND, "can't find this member"),
                 "plan not active": (INACTIVE, "says this plan is not active"),
                 "coverage ended": (ended, "Coverage ended on Nov 30, 2026"),
                 "still confirming": (PENDING, "is still confirming this coverage")}
        for number, (name, (answer, said)) in enumerate(cases.items()):
            with self.subTest(name):
                visit = await self.visit(FRIDAY, f"{9 + number}:00" if number else "09:00")
                await self.checked(visit, answer)
                told = [row.message for row in await self.bell(self.chi) if row.subject_key == str(ident(visit))]
                self.assertEqual(len(told), 0 if said is None else 1)
                if said is not None:
                    self.assertIn(said, told[0])

    async def test_what_nobody_can_fix_rings_nobody(self):
        no_plan = await self.visit(FRIDAY, "09:00", pat_num=14)          # no insurance on file
        self.system.people[14] = person(14, "Giraffe", "Dent")
        await self.checked(no_plan)
        refused = await self.visit(FRIDAY, "10:00")
        self.insurer.script = [InsurerAnswer(reference="ec_79", rejections=(Rejection("79", rule.AT_PAYER),))]
        await self.checked(refused)                                       # FumiSync's own to fix
        gave_up = await self.visit(THURSDAY, "15:01")                     # starts in a minute: asking again cannot help
        self.insurer.script = [NOT_ANSWERING]
        self.assertEqual(await self.checked(gave_up), "done")
        self.assertEqual([check.outcome for check in await self.checks_of()], ["no_insurance", "not_checked", "no_answer"])
        self.assertEqual(await self.bell(), [])

    async def test_the_same_problem_found_again_rings_nobody_again(self):
        visit = await self.visit(FRIDAY)
        await self.checked(visit, MEMBER_NOT_FOUND)
        first = {row.id for row in await self.bell()}
        mine = (await self.bell(self.chi))[0]
        mine.read_at = NOW
        await self.db.commit()
        await self.checked(visit, MEMBER_NOT_FOUND, now=NOW + timedelta(minutes=5))
        again = await self.bell()
        self.assertEqual(({row.id for row in again}, len(again)), (first, 4))
        self.assertIsNotNone((await self.bell(self.chi))[0].read_at)   # what was read stays read

    async def test_another_problem_replaces_the_notice(self):
        visit = await self.visit(FRIDAY)
        await self.checked(visit, MEMBER_NOT_FOUND)
        first = {row.id for row in await self.bell()}
        await self.checked(visit, WRONG_ID, now=NOW + timedelta(minutes=5))
        now_rung = await self.bell()
        self.assertEqual(len(now_rung), 4)
        self.assertFalse(first & {row.id for row in now_rung})
        self.assertEqual({("member ID doesn't match" in row.message, row.read_at) for row in now_rung}, {(True, None)})

    async def test_a_visit_that_is_fixed_leaves_the_bell_and_other_visits_stay(self):
        fixed, still = await self.visit(FRIDAY, "09:00"), await self.visit(FRIDAY, "11:00", pat_num=13)
        await self.checked(fixed, MEMBER_NOT_FOUND)
        await self.checked(still, MEMBER_NOT_FOUND)
        await self.checked(fixed, active(), now=NOW + timedelta(minutes=5))
        self.assertEqual({row.subject_key for row in await self.bell()}, {str(ident(still))})

    async def test_paying_themselves_takes_the_notice_out(self):
        visit = await self.visit(FRIDAY)
        await self.checked(visit, MEMBER_NOT_FOUND)
        await checks.paying_themselves(self.db, self.clinic, ident(visit), by=ident(self.ada), now=NOW)
        await self.db.commit()
        self.assertEqual(await self.bell(), [])

    async def test_an_insurer_not_answering_a_check_again_leaves_the_notice_until_it_answers(self):
        visit = await self.visit(MONDAY)
        await self.checked(visit, MEMBER_NOT_FOUND)
        self.insurer.script = [NOT_ANSWERING]
        self.insurer.usual = active()
        again = await self.asked_check(visit, NOW + timedelta(minutes=5))
        self.assertEqual(await self.run_check(again, NOW + timedelta(minutes=5)), "later")
        self.assertEqual(len(await self.bell()), 4)
        self.assertEqual(await self.run_check(again, NOW + timedelta(minutes=7)), "done")
        self.assertEqual(await self.bell(), [])

    async def test_a_cancelled_or_moved_visit_leaves_the_bell_when_its_check_is_dropped(self):
        clocks = {"cancelled": "09:00", "moved": "10:00", "given to another patient": "11:00"}
        for name, change in {"cancelled": "cancel", "moved": "move", "given to another patient": "give"}.items():
            with self.subTest(name):
                visit = await self.visit(MONDAY, clocks[name])
                await self.checked(visit, MEMBER_NOT_FOUND)
                self.assertTrue(await self.bell())
                # FumiSync's own check for the visit's day, still waiting when the visit changes.
                await self.db.execute(delete(EligibilityCheck).where(EligibilityCheck.appointment_id == ident(visit)))
                own = EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.VISIT, appointment_id=ident(visit),
                                       patient_id=self.patient_of(visit), visit_on=MONDAY, state=checks.DUE,
                                       due_at=NOW, created_at=NOW)
                self.db.add(own)
                await self.db.commit()
                if change == "cancel":
                    visit.status = "Cancelled"
                    await self.db.commit()
                elif change == "move":
                    await self.move(visit, TUESDAY)
                else:
                    await self.give_to(visit, 14)
                self.assertEqual(await self.run_check(own), "dropped")
                self.assertEqual(await self.bell(), [])

    async def test_a_check_dropped_because_checks_run_by_hand_leaves_the_notice(self):
        visit = await self.visit(MONDAY)
        await self.checked(visit, MEMBER_NOT_FOUND)
        await self.db.execute(delete(EligibilityCheck).where(EligibilityCheck.appointment_id == ident(visit)))
        own = EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.VISIT, appointment_id=ident(visit),
                               patient_id=self.patient_of(visit), visit_on=MONDAY, state=checks.DUE, due_at=NOW,
                               created_at=NOW)
        self.db.add(own)
        (await self.chosen()).automatic = False
        await self.db.commit()
        self.assertEqual(await self.run_check(own), "dropped")
        self.assertEqual(len(await self.bell()), 4)

    async def test_a_clinic_with_the_bell_off_is_not_rung(self):
        (await self.chosen()).bell = False
        await self.db.commit()
        await self.checked(await self.visit(FRIDAY), MEMBER_NOT_FOUND)
        self.assertEqual(await self.bell(), [])

    async def test_a_quick_check_rings_nobody(self):
        self.insurer.usual = MEMBER_NOT_FOUND
        quick = await checks.quick_check(self.db, self.clinic, 13, name="Elephant Dent", by=ident(self.ada), now=NOW)
        await self.db.commit()
        self.assertEqual(await self.run_check(quick), "done")
        self.assertEqual(await self.bell(), [])

    async def test_only_the_clinics_own_team_is_rung(self):
        other = await self.another_clinic()
        outsider = Users(id=uuid4(), full_name="Outsider", email="out@else.example", password="x")
        self.db.add(outsider)
        await self.db.flush()
        self.db.add(RoleAssignment(id=uuid4(), user_id=outsider.id, scope_type=ScopeType.CLINIC, role=RoleType.STAFF,
                                   clinic_id=other.id, is_active=True))
        await self.db.commit()
        await self.checked(await self.visit(FRIDAY), MEMBER_NOT_FOUND)
        self.assertNotIn(outsider.id, {row.user_id for row in await self.bell()})

    async def test_trouble_with_the_bell_never_loses_the_checks_result(self):
        visit = await self.visit(FRIDAY)
        self.insurer.usual = MEMBER_NOT_FOUND
        check = await self.asked_check(visit)
        with patch.object(notices, "to_fix", AsyncMock(side_effect=RuntimeError("the bell broke"))), \
                self.assertLogs(checks.logger, "ERROR") as logged:
            self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, saved.reason), ("done", "to_fix", rule.MEMBER_NOT_FOUND))
        self.assertEqual((await self.bell(), logged.records[0].error_type), ([], "RuntimeError"))

    async def test_a_bell_the_database_refuses_never_loses_the_checks_result(self):
        visit = await self.visit(FRIDAY)
        self.insurer.usual = MEMBER_NOT_FOUND
        check = await self.asked_check(visit)

        async def refused_by_the_database(db, clinic_id, appointment_id, **_):
            db.add(UserNotification(id=uuid4(), user_id=None, kind=notices.KIND, clinic_id=clinic_id, message="x"))
            await db.flush()
        with patch.object(notices, "to_fix", refused_by_the_database), self.assertLogs(checks.logger, "ERROR") as logged:
            self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, logged.records[0].error_type), ("done", "to_fix", "IntegrityError"))
        self.assertEqual(await self.bell(), [])

    async def test_a_result_that_was_not_saved_rings_nobody(self):
        visit = await self.visit(FRIDAY)
        self.insurer.usual = MEMBER_NOT_FOUND
        check = await self.asked_check(visit)

        async def during():   # the check is dropped while the insurer is asked: its answer is not the visit's
            await self.db.execute(update(EligibilityCheck).where(EligibilityCheck.id == ident(check))
                                  .values(state=checks.DROPPED, due_at=None, reason=checks.VISIT_OFF)
                                  .execution_options(synchronize_session=False))
            await self.db.commit()
        self.insurer.during = during
        with self.assertLogs(checks.logger, "WARNING"):
            self.assertIsNone(await self.run_check(check))
        self.assertEqual(((await self.only_check(visit)).state, await self.bell()), ("dropped", []))

    async def test_nobody_is_told_about_a_clinic_that_is_off_or_a_visit_that_is_not_its_own(self):
        visit = await self.visit(FRIDAY)
        await self.checked(visit, MEMBER_NOT_FOUND)
        other = await self.another_clinic()
        finding = rule.Finding(rule.Outcome.TO_FIX, rule.MEMBER_NOT_FOUND)
        self.assertFalse(await notices.to_fix(self.db, other.id, ident(visit), finding=finding, insurer="Metlife", now=NOW))
        self.assertFalse(await notices.to_fix(self.db, uuid4(), ident(visit), finding=finding, insurer="Metlife", now=NOW))
        self.assertEqual(len(await self.bell()), 4)       # this clinic's own notice is not theirs to touch
        (await self.chosen()).enabled = False
        await self.db.flush()
        self.assertFalse(await notices.to_fix(self.db, self.clinic_id, ident(visit), finding=finding, insurer="Metlife",
                                              now=NOW))
        await self.db.commit()
        self.assertEqual(await self.bell(), [])           # and what the bell said is taken out

    async def test_a_dental_system_that_failed_first_still_rings_the_bell_afterwards(self):
        # A read that failed rolls the session back; the clinic read before it must be read anew.
        broken, visit = await self.visit(FRIDAY, "09:00", pat_num=15), await self.visit(FRIDAY, "10:00")
        self.insurer.usual = MEMBER_NOT_FOUND
        first, second = await self.asked_check(broken), await self.asked_check(visit)
        failing = self.system.coverages

        async def coverages(patient_id):
            if patient_id == 15:
                raise ProviderUnavailable("down")
            return await failing(patient_id)
        self.system.coverages = coverages
        self.assertEqual(await self.run_check(first), "later")
        self.assertEqual(await self.run_check(second), "done")
        self.assertEqual({row.subject_key for row in await self.bell()}, {str(ident(visit))})


class VisitsNoLongerComingTests(WithATeam):
    def rang(self, visit) -> EligibilityCheck:
        """The check behind a notice written by hand: a notice is only ever saved with the result
        that rang it."""
        return EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.VISIT, appointment_id=ident(visit),
                                patient_id=self.patient_of(visit), visit_on=THURSDAY, state="done", outcome="to_fix",
                                reason=rule.MEMBER_NOT_FOUND, created_at=NOW, checked_at=NOW)

    async def test_the_sweep_takes_out_the_notice_of_a_visit_given_to_another_patient(self):
        # What was wrong with the first patient's insurance says nothing of the second's (review, 2026-12-19).
        visit, other = await self.visit(FRIDAY, "09:00"), await self.visit(FRIDAY, "10:00")
        self.insurer.usual = MEMBER_NOT_FOUND
        for coming in (visit, other):
            await self.run_check(await self.asked_check(coming))
        self.assertEqual(len(await self.bell()), 8)
        self.assertEqual(await notices.clear_stale(self.db, now=NOW), 0)     # both still theirs to fix
        await self.give_to(visit, 14)
        self.assertEqual(await notices.clear_stale(self.db, now=NOW), 4)
        self.assertEqual({row.subject_key for row in await self.bell()}, {str(ident(other))})
        # Given back before anyone fixed it: the other visit's notices are left alone. The first
        # patient's problem is on the page again (its list of visits to fix); the bell rings with
        # a result, and none is new, so it is not rung a second time.
        await self.give_to(visit, 13)
        self.assertEqual(await notices.clear_stale(self.db, now=NOW), 0)
        self.assertEqual({row.subject_key for row in await self.bell()}, {str(ident(other))})

    async def test_the_sweep_takes_out_a_notice_a_later_fine_answer_left_behind(self):
        # A notice is taken out with the result that makes it untrue (checks._tell), and trouble
        # with the bell never loses a result. So a notice can outlive a "covered" saved while the
        # bell's table could not be written: the sweep takes it out.
        visit = await self.visit(FRIDAY)
        self.insurer.usual = MEMBER_NOT_FOUND
        await self.run_check(await self.asked_check(visit))
        self.assertEqual(len(await self.bell()), 4)
        fine = self.rang(visit)
        fine.outcome, fine.reason, fine.visit_on = "covered", rule.COVERED, FRIDAY
        fine.created_at = fine.checked_at = NOW + timedelta(hours=1)
        self.db.add(fine)
        await self.db.commit()
        self.assertEqual(await notices.clear_stale(self.db, now=NOW + timedelta(hours=2)), 4)
        self.assertEqual(await self.bell(), [])

    async def test_a_notice_stays_while_the_visit_is_being_checked_again(self):
        visit = await self.visit(FRIDAY)
        self.insurer.usual = MEMBER_NOT_FOUND
        await self.run_check(await self.asked_check(visit))
        await self.asked_check(visit, NOW + timedelta(minutes=5))            # "Check again", not answered yet
        self.assertEqual(await notices.clear_stale(self.db, now=NOW + timedelta(minutes=6)), 0)
        self.assertEqual(len(await self.bell()), 4)

    async def test_the_sweep_takes_out_the_notices_of_visits_cancelled_or_past(self):
        coming, cancelled, past = (await self.visit(FRIDAY, "09:00"), await self.visit(FRIDAY, "10:00"),
                                   await self.visit(THURSDAY, "09:00"))
        self.insurer.usual = MEMBER_NOT_FOUND
        for visit in (coming, cancelled):
            await self.run_check(await self.asked_check(visit))
        past_notice = UserNotification(id=uuid4(), user_id=ident(self.chi), kind=notices.KIND, clinic_id=self.clinic_id,
                                       message="Yesterday's", subject_key=str(ident(past)))
        gone = UserNotification(id=uuid4(), user_id=ident(self.chi), kind=notices.KIND, clinic_id=self.clinic_id,
                                message="A visit that is gone", subject_key=str(uuid4()))
        odd = UserNotification(id=uuid4(), user_id=ident(self.chi), kind=notices.KIND, clinic_id=self.clinic_id,
                               message="Not a visit's id", subject_key="not-an-id")
        other = UserNotification(id=uuid4(), user_id=ident(self.chi), kind="booking_not_written",
                                 clinic_id=self.clinic_id, message="Another kind")
        self.db.add_all([past_notice, gone, odd, other, self.rang(past)])
        cancelled.status = "Cancelled"
        await self.db.commit()
        # The cancelled visit's four and the one of a visit that is gone. Thursday still: today's stays.
        self.assertEqual(await notices.clear_stale(self.db, now=NOW), 5)
        self.assertFalse(self.db.in_transaction())    # saved, not left open on the worker's connection
        self.assertEqual(await notices.clear_stale(self.db, now=at(FRIDAY, 0, 1)), 1)
        left = (await self.db.scalars(select(UserNotification).execution_options(populate_existing=True))).all()
        self.assertEqual(sorted((row.kind, row.subject_key) for row in left if row.user_id == ident(self.chi)),
                         sorted([("booking_not_written", None), ("eligibility_to_fix", "not-an-id"),
                                 ("eligibility_to_fix", str(ident(coming)))]))
        self.assertEqual(await notices.clear_stale(self.db, now=at(FRIDAY, 0, 1)), 0)

    async def test_a_day_is_past_on_the_clinics_own_calendar(self):
        self.clinic.clinic_timezone = "America/New_York"
        await self.db.commit()
        visit = await self.visit(THURSDAY, "23:30")
        self.db.add(UserNotification(id=uuid4(), user_id=ident(self.chi), kind=notices.KIND, clinic_id=self.clinic_id,
                                     message="Thursday's", subject_key=str(ident(visit))))
        self.db.add(self.rang(visit))
        await self.db.commit()
        self.assertEqual(await notices.clear_stale(self.db, now=at(FRIDAY, 4, 59)), 0)   # 23:59 on Thursday there
        self.assertEqual(await notices.clear_stale(self.db, now=at(FRIDAY, 5, 0)), 1)

    async def test_nothing_to_look_at_is_no_work(self):
        self.assertEqual(await notices.clear_stale(self.db, now=NOW), 0)


# ------------------------------------------------------------------ the morning email

class TheMorningEmailTests(WithATeam):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        (await self.chosen()).morning_email = True
        await self.db.commit()

    async def to_fix(self, day=FRIDAY, clock="09:00", *, answer=MEMBER_NOT_FOUND, when=NOW, pat_num=13):
        visit = await self.visit(day, clock, pat_num=pat_num)
        self.insurer.usual = answer
        await self.run_check(await self.asked_check(visit, when), when)
        return visit

    def result(self, visit, clinic_id=None, **fields) -> EligibilityCheck:
        """A check's saved row, written by hand."""
        return EligibilityCheck(**{
            "id": uuid4(), "clinic_id": clinic_id or self.clinic_id, "kind": checks.VISIT, "appointment_id": ident(visit),
            "patient_id": self.patient_of(visit), "visit_on": FRIDAY, "state": "done", "outcome": "to_fix",
            "reason": rule.MEMBER_NOT_FOUND, "created_at": NOW, "checked_at": NOW, **fields})

    async def test_a_visit_given_to_another_patient_is_not_counted(self):
        visit = await self.to_fix(FRIDAY, "09:00")
        await self.to_fix(FRIDAY, "10:00")
        morning = datetime(2026, 12, 18, 7, 5)
        self.assertEqual(await notices.needing_a_fix(self.db, self.clinic_id, morning), {FRIDAY: 2})
        await self.give_to(visit, 14)
        self.assertEqual(await notices.needing_a_fix(self.db, self.clinic_id, morning), {FRIDAY: 1})

    async def emails(self) -> list[OutboundEmail]:
        return list((await self.db.scalars(select(OutboundEmail).order_by(OutboundEmail.created_at)
                                           .execution_options(populate_existing=True))).all())

    async def test_on_a_morning_with_something_to_fix_the_managers_get_one_email(self):
        await self.to_fix(FRIDAY, "09:00")
        await self.to_fix(FRIDAY, "14:00")
        await self.to_fix(MONDAY, "09:00", when=at(FRIDAY, 6))   # three days on: not in this morning's
        await self.to_fix(date(2026, 12, 20), "10:00", when=at(FRIDAY, 6))
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 1)
        [email] = await self.emails()
        data = decode_json_secret(email.data)
        self.assertEqual((email.to_email, email.kind, email.replace_key),
                         ("bola@clinic.example", "eligibility_to_fix", f"eligibility_to_fix:{self.clinic_id}"))
        self.assertEqual(data, {"name": "Bola", "clinic": "Sunrise", "practice_system": practice_system_name(self.clinic),
                                "total": 3, "days": [["Today, Fri 18 Dec", 2], ["Sun 20 Dec", 1]],
                                "link": f"{app_config.frontend_base_url}/clinic/{self.clinic_id}/eligibility"})
        self.assertTrue(data["practice_system"] and data["link"].startswith("https://"))
        self.assertEqual(utc(email.expires_at), at(FRIDAY, 13, 5))   # this morning's only
        self.assertEqual((await self.chosen()).emailed_on, FRIDAY)
        for detail in ("Elephant", "88877788", "1984", "Metlife"):   # no patient, no member ID, no insurer
            self.assertNotIn(detail, str(data))

    async def test_tomorrow_is_named_and_a_visit_already_under_way_is_not_counted(self):
        await self.to_fix(THURSDAY, "07:30", when=at(THURSDAY, 6))
        await self.to_fix(THURSDAY, "06:30", when=at(THURSDAY, 6))   # started before the email goes
        await self.to_fix(FRIDAY, "09:00", when=at(THURSDAY, 6))
        await self.to_fix(date(2026, 12, 19), "09:00", when=at(THURSDAY, 6))
        await notices.morning_emails(self.db, now=at(THURSDAY, 7, 5))
        self.assertEqual(decode_json_secret((await self.emails())[0].data)["days"],
                         [["Today, Thu 17 Dec", 1], ["Tomorrow, Fri 18 Dec", 1], ["Sat 19 Dec", 1]])

    async def test_a_morning_with_nothing_to_fix_sends_nothing_and_is_decided_once(self):
        fine = await self.visit(FRIDAY)
        await self.run_check(await self.asked_check(fine))
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 0)
        self.assertEqual((await self.emails(), (await self.chosen()).emailed_on), ([], FRIDAY))
        await self.to_fix(FRIDAY, "15:00", when=at(FRIDAY, 9))    # found later: the bell tells them
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 9, 5)), 0)
        self.assertEqual(await self.emails(), [])

    async def test_only_visits_whose_newest_check_needs_fixing_are_counted(self):
        fixed = await self.to_fix(FRIDAY, "09:00")
        self.insurer.usual = active()
        await self.run_check(await self.asked_check(fixed, NOW + timedelta(minutes=5)), NOW + timedelta(minutes=5))
        being_checked = await self.to_fix(FRIDAY, "10:00")
        await self.asked_check(being_checked, NOW + timedelta(minutes=5))     # Check again pressed, not answered yet
        cancelled = await self.to_fix(FRIDAY, "11:00")
        cancelled.status = "Cancelled"
        await self.db.commit()
        silent = await self.to_fix(FRIDAY, "11:46", answer=NOT_ANSWERING, when=at(FRIDAY, 11, 45))   # nobody can fix that
        self.assertEqual(((await self.checks_of(silent))[0].state, (await self.checks_of(silent))[0].outcome), ("done", "no_answer"))
        paying = await self.to_fix(FRIDAY, "13:00")
        await checks.paying_themselves(self.db, self.clinic, ident(paying), by=ident(self.ada),
                                       now=NOW + timedelta(minutes=1))
        await self.db.commit()
        self.assertEqual(await notices.needing_a_fix(self.db, self.clinic_id, datetime(2026, 12, 18, 7, 5)), {})
        other = await self.another_clinic()
        theirs = await self.visit(FRIDAY, "14:00", clinic=other)
        self.db.add(self.result(theirs, other.id))
        await self.db.commit()
        self.assertEqual(await notices.needing_a_fix(self.db, self.clinic_id, datetime(2026, 12, 18, 7, 5)), {})
        await self.to_fix(FRIDAY, "16:00", answer=INACTIVE)
        await self.to_fix(FRIDAY, "17:00", answer=PENDING)
        still = await self.to_fix(FRIDAY, "18:00")
        # A check FumiSync dropped afterwards asked nothing: the visit's last answer still stands.
        self.db.add(self.result(still, state="dropped", outcome=None, reason=checks.BY_HAND, created_at=NOW + timedelta(hours=1)))
        await self.db.commit()
        self.assertEqual(await notices.needing_a_fix(self.db, self.clinic_id, datetime(2026, 12, 18, 7, 5)), {FRIDAY: 3})

    async def test_it_goes_from_the_clinics_check_time_and_never_after_noon(self):
        await self.to_fix(FRIDAY, "15:00")
        for moment in (at(FRIDAY, 6, 59), at(FRIDAY, 12, 0), at(FRIDAY, 18, 0)):
            self.assertEqual(await notices.morning_emails(self.db, now=moment), 0)
        self.assertIsNone((await self.chosen()).emailed_on)   # a morning that was missed is not decided at all
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 11, 59)), 1)

    async def test_the_clinics_own_clock_and_check_time_decide(self):
        self.clinic.clinic_timezone = "America/New_York"
        (await self.chosen()).check_hour = 8
        await self.db.commit()
        await self.to_fix(FRIDAY, "15:00")
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 12, 59)), 0)   # 7:59 there
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 13, 0)), 1)    # 8:00
        self.assertEqual((await self.chosen()).emailed_on, FRIDAY)

    async def test_it_waits_for_the_mornings_own_checks_but_no_longer_than_an_hour(self):
        await self.to_fix()
        await self.visit(MONDAY, "09:00", pat_num=16)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)                    # Monday's visit: checked Friday morning
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 0)
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 59)), 0)
        self.assertIsNone((await self.chosen()).emailed_on)
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 8, 0)), 1)

    async def test_a_persons_check_or_a_retry_not_yet_due_does_not_hold_it_back(self):
        await self.to_fix()
        retrying = await self.visit(MONDAY, "09:00", pat_num=16)
        self.system.plans[16] = [coverage()]
        self.system.people[16] = person(16, "Zebra", "Dent")
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        self.insurer.usual = NOT_ANSWERING
        own = (await self.checks_of(retrying))[0]
        self.assertEqual(await self.run_check(own, at(FRIDAY, 7, 1)), "later")      # asked again at 7:02
        await self.asked_check(await self.visit(MONDAY, "11:00"), at(FRIDAY, 7, 1))  # a person's, waiting
        other = await self.another_clinic()                                          # another clinic's own, waiting
        self.db.add(self.result(await self.visit(MONDAY, "12:00", clinic=other), other.id, state="due", outcome=None,
                                reason=None, due_at=at(FRIDAY, 7)))
        await self.db.commit()
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 1)), 1)

    async def test_each_morning_is_decided_once_and_the_next_morning_again(self):
        await self.to_fix(MONDAY, "09:00", when=at(FRIDAY, 6))
        await self.to_fix(date(2026, 12, 19), "09:00", when=at(FRIDAY, 6))
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 1)
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 10)), 0)
        self.assertEqual(await notices.morning_emails(self.db, now=at(date(2026, 12, 19), 7, 5)), 1)
        self.assertEqual(len(await self.emails()), 2)

    async def test_two_runs_at_once_send_one_email(self):
        await self.to_fix()
        # The other run decided this morning between this run's reading the clinics and its own turn.
        wall = datetime(2026, 12, 18, 7, 5)
        self.assertEqual(await notices._morning_email(self.db, self.clinic_id, wall, 7, at(FRIDAY, 7, 5)), 1)
        self.assertEqual(await notices._morning_email(self.db, self.clinic_id, wall, 7, at(FRIDAY, 7, 5)), 0)
        await self.db.commit()
        self.assertEqual(len(await self.emails()), 1)

    async def test_nobody_is_emailed_unless_the_clinic_asked_and_is_on(self):
        await self.to_fix()
        switches = {"email off": {"morning_email": False}, "eligibility off": {"enabled": False}}
        for name, change in switches.items():
            with self.subTest(name):
                chosen = await self.chosen()
                for field, value in change.items():
                    setattr(chosen, field, value)
                await self.db.commit()
                self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 0)
                for field in change:
                    setattr(chosen, field, True)
                await self.db.commit()
        self.clinic.is_disabled = True
        await self.db.commit()
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 0)
        self.assertEqual((await self.emails(), (await self.chosen()).emailed_on), ([], None))

    async def test_with_no_manager_the_admins_get_it_and_staff_never_do(self):
        manager = await self.db.scalar(select(RoleAssignment).where(RoleAssignment.user_id == ident(self.bola)))
        manager.is_active = False
        await self.db.commit()
        await self.to_fix()
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 1)
        self.assertEqual([email.to_email for email in await self.emails()], ["ada@clinic.example"])

    async def test_every_manager_gets_their_own_email(self):
        efe = Users(id=uuid4(), full_name="Efe", email="efe@clinic.example", password="x")
        self.db.add(efe)
        await self.db.flush()
        self.db.add(RoleAssignment(id=uuid4(), user_id=efe.id, scope_type=ScopeType.CLINIC, role=RoleType.MANAGER,
                                   clinic_id=self.clinic_id, is_active=True))
        await self.db.commit()
        await self.to_fix()
        self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 2)
        emails = await self.emails()
        self.assertEqual(sorted(email.to_email for email in emails), ["bola@clinic.example", "efe@clinic.example"])
        self.assertEqual({decode_json_secret(email.data)["name"] for email in emails}, {"Bola", "Efe"})
        self.assertTrue(all(email.next_attempt_at is not None for email in emails))   # neither replaced the other's

    async def test_one_clinics_trouble_does_not_stop_the_others(self):
        other = ident(await self.another_clinic(morning_email=True))
        await self.to_fix()
        counted = notices.needing_a_fix

        async def breaks_for_the_other(db, clinic_id, wall):
            if clinic_id == other:
                raise RuntimeError("could not count")
            return await counted(db, clinic_id, wall)
        with patch.object(notices, "needing_a_fix", breaks_for_the_other), self.assertLogs(notices.logger, "ERROR") as logged:
            self.assertEqual(await notices.morning_emails(self.db, now=at(FRIDAY, 7, 5)), 1)
        self.assertEqual((logged.records[0].clinic_id, logged.records[0].error_type), (str(other), "RuntimeError"))
        # The clinic in trouble is left undecided: the next sweep tries it again.
        self.assertEqual(((await self.chosen()).emailed_on, (await self.chosen(other)).emailed_on), (FRIDAY, None))

    async def test_the_sweep_tidies_the_bell_sends_the_emails_and_rings_their_worker(self):
        @asynccontextmanager
        async def session():
            yield self.db
        await self.to_fix()
        ring = AsyncMock()
        with patch.object(sweep_worker, "worker_session", session), patch.object(line_queue, "ring_account_emails", ring), \
                patch.object(notices, "_now", lambda: at(FRIDAY, 7, 5)):
            await sweep_worker._tell_about_eligibility()
            ring.assert_awaited_once_with()
            await sweep_worker._tell_about_eligibility()      # nothing new: nobody is rung
            ring.assert_awaited_once_with()
            with patch.object(notices, "clear_stale", AsyncMock(side_effect=RuntimeError("broke"))), \
                    self.assertLogs(sweep_worker.logger, "ERROR"):
                await sweep_worker._tell_about_eligibility()  # its trouble never stops the sweep
        self.assertEqual(len(await self.emails()), 1)

    def test_the_sweep_tells_clinics_about_eligibility(self):
        self.assertIn("await _tell_about_eligibility()", inspect.getsource(sweep_worker.sweep))

    def test_the_email_names_the_clinic_the_days_and_nobody_else(self):
        email = messages.render("eligibility_to_fix", {
            "name": "Bola", "clinic": "Sunrise <Dental>", "practice_system": "Chairside Pro", "total": 3,
            "days": [["Today, Fri 18 Dec", 2], ["Sun 20 Dec", 1]], "link": "https://www.fumisync.com/clinic/1/eligibility"})
        self.assertEqual(email.subject, "Sunrise <Dental>: 3 visits need their insurance fixed")
        for said in ("Hi Bola", "3 visits need their insurance fixed before the patients arrive", "Today, Fri 18 Dec: 2 visits",
                     "Sun 20 Dec: 1 visit", "Fix it in Chairside Pro, then press Check again",
                     "Open Eligibility: https://www.fumisync.com/clinic/1/eligibility"):
            self.assertIn(said, email.text)
        self.assertIn("Sunrise &lt;Dental&gt;", email.html)
        self.assertNotIn("<Dental>", email.html)
        one = messages.render("eligibility_to_fix", {"name": "Bola", "clinic": "Sunrise", "practice_system": "Chairside Pro",
                                                     "total": 1, "days": [["Tomorrow, Fri 18 Dec", 1]], "link": "https://x"})
        self.assertEqual(one.subject, "Sunrise: 1 visit needs its insurance fixed")
        self.assertIn("1 visit needs its insurance fixed before the patient arrives", one.text)


# ------------------------------------------------------------------ which insurer a carrier is

class ChoosingAnInsurerTests(WithATeam):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # "Smile Co" is nothing the clearinghouse knows by that name: the nearest are offered.
        self.system.carriers[9] = InsuranceCarrier(9, "Smile Co", "")
        self.system.plans[13] = [coverage(carrier_name="Smile Co")]
        self.list.answers = {"Smile Co": [DELTA_CA, GUARDIAN], "64246": [GUARDIAN, CIGNA], "62308": [CIGNA]}

    async def unmatched(self, visit=None):
        """A visit whose check ended "this insurer needs choosing", and the carrier's row."""
        visit = visit or await self.visit(FRIDAY)
        await self.run_check(await self.asked_check(visit))
        [row] = await self.rows()
        return visit, row

    async def choose(self, row, payer=GUARDIAN, by=None, payer_id=None, now=NOW):
        return await settings.choose_insurer(self.db, self.clinic, ident(row), by=by or self.bola, payer_ref=payer.ref,
                                             payer_id=payer.payer_id if payer_id is None else payer_id, now=now)

    async def test_a_carrier_fumisync_could_not_place_waits_for_a_choice_with_the_nearest_offered(self):
        visit, row = await self.unmatched()
        self.assertEqual(((await self.only_check(visit)).reason, self.insurer.asked), (rule.INSURER_NOT_MATCHED, []))
        self.db.add(ClinicInsurer(id=uuid4(), clinic_id=self.clinic_id, carrier_ref="4", carrier_name="Aetna", state="matched",
                                  matched_by="name", payer_ref="AETNA", payer_id="60054", payer_name="Aetna",
                                  payer_checks="supported", looked_at=NOW))
        other = await self.another_clinic()
        self.db.add(ClinicInsurer(id=uuid4(), clinic_id=other.id, carrier_ref="1", carrier_name="Another clinic's",
                                  state="to_choose", looked_at=NOW))
        stranger = Users(id=uuid4(), full_name="Stranger", email="stranger@else.example", password="x")
        self.db.add(stranger)
        await self.db.commit()
        with self.assertRaises(HTTPException) as refused:
            await routes.list_clinic_insurers(self.clinic_id, current_user=stranger, db=self.db)
        self.assertEqual(refused.exception.status_code, 403)
        page = clinic_insurers_out(**await routes.list_clinic_insurers(self.clinic_id, current_user=self.chi, db=self.db))
        waiting, matched = page.items
        self.assertEqual((waiting.id, waiting.name, waiting.electronic_id, waiting.state, waiting.matched_by, waiting.insurer),
                         (ident(row), "Smile Co", None, "to_choose", None, None))
        self.assertEqual([(offer.ref, offer.payer_id, offer.name, offer.checks) for offer in waiting.offered],
                         [("QNJCP", "77777", "Delta Dental of California", "supported"), ("GRDN1", "64246", "Guardian", "supported")])
        self.assertEqual((matched.name, matched.state, matched.matched_by, matched.insurer.name, matched.offered),
                         ("Aetna", "matched", "name", "Aetna", []))

    async def test_choosing_one_that_was_offered_asks_the_clearinghouse_nothing(self):
        _, row = await self.unmatched()
        asked_before = list(self.list.queries)
        chosen = insurer_chosen_out(**await routes.choose_insurer(
            self.clinic_id, ident(row), insurer_choice_in(payer_ref="GRDN1", payer_id="whatever the browser says"),
            current_user=self.bola, db=self.db))
        [row] = await self.rows()
        self.assertEqual((row.state, row.matched_by, row.chosen_by, row.payer_ref, row.payer_id, row.payer_name,
                          row.payer_checks, row.offered),
                         ("matched", "person", ident(self.bola), "GRDN1", "64246", "Guardian", "supported", None))
        self.assertEqual((chosen.state, chosen.matched_by, chosen.insurer.name, chosen.insurer.payer_id, chosen.offered),
                         ("matched", "person", "Guardian", "64246", []))
        self.assertEqual(self.list.queries, asked_before)
        self.assertEqual((await self.log())[-1][:3], ("Bola", "insurer_chosen", (await self.log())[-1][2]))
        self.assertTrue((await self.log())[-1][2].startswith('Chose Guardian for the insurer "Smile Co" in '))

    async def test_one_found_by_searching_is_taken_from_the_clearinghouses_list_never_from_the_browser(self):
        _, row = await self.unmatched()
        self.list.queries.clear()
        states = []

        async def note():
            states.append(self.db.in_transaction())
        self.searched.during = note
        await routes.choose_insurer(self.clinic_id, ident(row), insurer_choice_in(payer_ref=" HGJLR ", payer_id=" 62308 "),
                                    current_user=self.bola, db=self.db)
        [row] = await self.rows()
        self.assertEqual((row.payer_ref, row.payer_id, row.payer_name), ("HGJLR", "62308", "Cigna"))
        self.assertEqual((self.list.queries, self.list.waited[-1]), (["62308"], True))
        self.assertEqual(states, [False])   # the clearinghouse is asked outside any transaction

    async def test_a_clinic_switched_off_while_the_list_is_searched_chooses_nothing(self):
        _, row = await self.unmatched()

        async def dso_switches_it_off():
            clinic = await self.db.get(RegisteredClinics, self.clinic_id)
            clinic.is_disabled = True
            await self.db.commit()
        self.searched.during = dso_switches_it_off
        with self.assertRaises(PermissionDenied):
            await self.choose(row, CIGNA)
        [row] = await self.rows()
        self.assertEqual((row.state, row.chosen_by, await self.log()), ("to_choose", None, []))

    async def test_an_insurer_that_is_not_in_the_list_is_refused(self):
        _, row = await self.unmatched()
        made_up = Payer("NOPE1", "62308", "Made Up Insurance")
        self.list.queries.clear()
        for payer, payer_id in ((made_up, None), (CIGNA, ""), (CIGNA, "  ")):
            with self.assertRaises(InvalidRequest) as refused:
                await self.choose(row, payer, payer_id=payer_id)
            self.assertEqual(refused.exception.detail, settings.NOT_LISTED)
        self.assertEqual(self.list.queries, ["62308"])   # with no id to search by, the clearinghouse is not asked
        self.list.error = ProviderUnavailable("down")
        with self.assertRaises(OperationFailed) as failed:
            await self.choose(row, CIGNA)
        self.assertEqual(failed.exception.detail, settings.LIST_DOWN)
        [row] = await self.rows()
        self.assertEqual((row.state, row.chosen_by), ("to_choose", None))

    async def test_staff_choose_nothing_and_another_clinics_insurer_is_not_found(self):
        _, row = await self.unmatched()
        with self.assertRaises(HTTPException) as refused:
            await routes.choose_insurer(self.clinic_id, ident(row), insurer_choice_in(payer_ref="GRDN1"),
                                        current_user=self.chi, db=self.db)
        self.assertEqual(refused.exception.status_code, 403)
        other = await self.another_clinic()
        theirs = ClinicInsurer(id=uuid4(), clinic_id=other.id, carrier_ref="9", carrier_name="Smile Co",
                               state="to_choose", looked_at=NOW, offered=[{"ref": "GRDN1", "payer_id": "64246",
                                                                           "name": "Guardian", "checks": "supported"}])
        self.db.add(theirs)
        await self.db.commit()
        for insurer_id in (theirs.id, uuid4()):
            with self.assertRaises(NotFound):
                await settings.choose_insurer(self.db, self.clinic, insurer_id, by=self.ada, payer_ref="GRDN1")
        self.assertEqual(theirs.state, "to_choose")

    async def test_the_visits_that_waited_on_the_choice_are_checked_at_once(self):
        visit, row = await self.unmatched()
        self.assertEqual(len(await self.bell()), 4)       # the team was told it needs choosing
        chosen = await self.choose(row)
        self.assertEqual(chosen["visits_checked"], 1)
        self.rung.assert_awaited_once_with()
        first, again = await self.checks_of(visit)
        self.assertEqual((again.state, again.asked_by, utc(again.due_at)), (checks.DUE, ident(self.bola), NOW))
        self.assertEqual(await self.run_check(again), "done")
        self.assertEqual((self.insurer.asked[0].payer_id, (await self.checks_of(visit))[1].outcome), ("64246", "covered"))
        self.assertEqual(await self.bell(), [])           # and the notice is gone once it is covered

    async def test_only_the_coming_visits_that_waited_on_this_carrier_are_checked(self):
        waited, row = await self.unmatched()
        cancelled, _ = await self.unmatched(await self.visit(FRIDAY, "10:00"))
        cancelled.status = "Cancelled"
        past, _ = await self.unmatched(await self.visit(THURSDAY, "16:00"))
        asked_again, _ = await self.unmatched(await self.visit(FRIDAY, "11:00"))
        await self.asked_check(asked_again, NOW + timedelta(minutes=1))            # being checked already
        self.system.plans[21] = [coverage(carrier_id=11, carrier_name="Other Co")]  # another carrier, also unmatched
        self.system.people[21] = person(21, "Hippo", "Dent")
        self.system.carriers[11] = InsuranceCarrier(11, "Other Co", "")
        self.list.answers["Other Co"] = [DELTA_CA]
        other_carrier = await self.visit(FRIDAY, "12:00", pat_num=21)
        await self.run_check(await self.asked_check(other_carrier))
        await self.db.commit()
        row = next(found for found in await self.rows() if found.carrier_name == "Smile Co")
        # FumiSync's own later check of a visit, dropped without asking: the visit still waits on the choice.
        dropped_since = await self.visit(FRIDAY, "13:00")
        await self.run_check(await self.asked_check(dropped_since))
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.VISIT, visit_on=FRIDAY,
                                     appointment_id=ident(dropped_since), patient_id=self.patient_of(dropped_since),
                                     state="dropped", reason=checks.BY_HAND, created_at=NOW + timedelta(minutes=2)))
        # A visit this carrier already answered for (it was matched once): nothing waits there.
        answered = await self.visit(FRIDAY, "14:00")
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.VISIT, visit_on=FRIDAY,
                                     appointment_id=ident(answered), patient_id=self.patient_of(answered),
                                     state="done", outcome="to_fix", reason=rule.MEMBER_NOT_FOUND,
                                     insurer_name="Smile Co", created_at=NOW, checked_at=NOW))
        await self.db.commit()
        chosen = await self.choose(row, now=at(FRIDAY, 8))                           # Friday morning: Thursday's has passed
        self.assertEqual(chosen["visits_checked"], 2)
        states = {name: [check.state for check in await self.checks_of(visit)]
                  for name, visit in (("waited", waited), ("cancelled", cancelled), ("past", past),
                                      ("asked again", asked_again), ("other carrier", other_carrier),
                                      ("dropped since", dropped_since), ("answered", answered))}
        self.assertEqual(states, {"waited": ["done", "due"], "cancelled": ["done"], "past": ["done"],
                                  "asked again": ["done", "due"], "other carrier": ["done"],
                                  "dropped since": ["done", "dropped", "due"], "answered": ["done"]})

    async def test_with_eligibility_off_the_choice_is_kept_and_nothing_is_checked(self):
        visit, row = await self.unmatched()
        await settings.switch_off(self.db, self.clinic, by=self.ada)
        chosen = await self.choose(row)
        self.assertEqual((chosen["visits_checked"], chosen["state"], len(await self.checks_of(visit))), (0, "matched", 1))
        self.rung.assert_not_awaited()

    async def test_a_persons_choice_stands_for_the_next_patient(self):
        _, row = await self.unmatched()
        await self.choose(row)
        self.list.queries.clear()
        await self.run_check(await self.asked_check(await self.visit(MONDAY), NOW + timedelta(minutes=1)),
                             NOW + timedelta(minutes=1))
        self.assertEqual((self.insurer.asked[-1].payer_id, self.list.queries), ("64246", []))

    async def test_searching_the_clearinghouses_insurers(self):
        states = []

        async def note():
            states.append(self.db.in_transaction())
        self.searched.during = note
        found = await routes.search_insurers(self.clinic_id, query="  64246 ", current_user=self.bola, db=self.db)
        self.assertEqual(states, [False])
        self.assertEqual([(item["ref"], item["payer_id"], item["name"], item["checks"]) for item in found["items"]],
                         [("GRDN1", "64246", "Guardian", "supported"), ("HGJLR", "62308", "Cigna", "supported")])
        self.assertEqual((self.list.queries, self.list.waited), (["64246"], [True]))
        for short in ("", " ", "a"):
            self.assertEqual(await settings.search_insurers(self.db, short), {"items": []})
        self.assertEqual(len(self.list.queries), 1)   # a search too short asks nothing
        for trouble in (ProviderUnavailable("down"), CircuitBreakerOpenError("open")):
            self.list.error = trouble
            with self.assertRaises(OperationFailed) as failed:
                await settings.search_insurers(self.db, "Guardian")
            self.assertEqual(failed.exception.detail, settings.LIST_DOWN)
        with self.assertRaises(HTTPException) as refused:
            await routes.search_insurers(self.clinic_id, query="Guardian", current_user=self.chi, db=self.db)
        self.assertEqual(refused.exception.status_code, 403)

    async def test_a_clinic_switched_off_by_its_dso_chooses_nothing(self):
        _, row = await self.unmatched()
        self.clinic.is_disabled = True
        await self.db.commit()
        with self.assertRaises(PermissionDenied):
            await self.choose(row)


class ReadinessTests(unittest.TestCase):
    def test_the_app_is_not_ready_without_the_settings_migration(self):
        probes = " ".join(database.REQUIRED_SCHEMA)
        for needed in ("write_back, bell, morning_email, emailed_on FROM clinic_eligibility",
                       "FROM eligibility_permissions", "SELECT subject_key FROM user_notifications"):
            self.assertIn(needed, probes)


if __name__ == "__main__":
    unittest.main()
