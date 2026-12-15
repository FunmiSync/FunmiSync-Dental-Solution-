"""A clinic's settings page: the owner's decisions of 2026-12-03.

1. On the page: the dental system's keys, the CRM key and location, the chair map, the
   webhook secret, the clinic's name and timezone.
2. Keys live in clinic_integrations, one row per connection.
3. The clinic's admins and managers change them; its whole team sees the page and, since
   2026-12-06, the webhook secret itself; no DSO role.
4. Keys are checked first: refused keys are not saved; keys are saved unchecked when the
   provider cannot answer. New OpenDental keys restart a line waiting for them.
5. Saved keys are never shown: only who changed them and when.
6. A rotated webhook secret: the old one stops at once (the owner's decision of 2026-12-06,
   replacing the 24 hours), and the whole team is told in the app to paste the new one into
   the CRM; the notice closes once the CRM sends it.
7. The timezone can change, but only to the clock the CRM location keeps.
8. Every change is in the clinic's log as who changed what: never a key; plain settings old -> new.
"""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update

from app.controllers.webhooks import webhook_config as webhook_config_routes
from app.controllers.workspaces import clinic_settings as routes
from app.domain.errors import CredentialsRejected
from app.infrastructure import line_queue
from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ghl.client import GhlAuthError, GhlNotFoundError, GhlNotReachedError, GhlRequestError
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.client import OpenDentalAuthError, OpenDentalUnavailableError, openDentalApi
from app.models.entities import (
    AlertEmail, Audit_logs, ClinicFirstLoad, ClinicIntegrations, RegisteredClinics, SyncAlert, UserNotification,
)
from app.schemas.api import chair_map_in, clinic_details_in, clinic_settings_out, crm_connection_in, dental_keys_in
from app.security.encryption import decode_json_secret, decode_secret, encrypt_secret
from app.services import clinic_line, clinic_settings, crm_webhook_service, notification_service, sync_alerts
from app.services.clinic_time import format_local
from app.services.crm_webhook_service import WEBHOOK_SECRET_CHANGED
from app.services.clinic_health import KEY_CHECKS, KEYS_REJECTED
from app.services.dso_clinic_page_service import has_invalid_clinic_config
from app.services.errors import Conflict, InvalidRequest, PermissionDenied
from test_clinic_team import ClinicTeamTestCase, setUpModule, tearDownModule  # noqa: F401  (the module's guards)

MAP = {"Scheduled": [{"calendar_id": "calendar", "operatories": [1, 2]}]}


class SettingsTestCase(ClinicTeamTestCase):
    """Harbour (a Bright Smiles clinic): Kemi is its admin, Sade its staff; Tola owns the DSO
    and is not on Harbour's team. Femi owns Lagoon, a stand-alone clinic."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.harbour.operatory_calendar_map = MAP
        await self.db.commit()
        self.check_keys = AsyncMock()  # the dental system accepts the keys unless a test says otherwise
        self.crm_timezone = AsyncMock(return_value="UTC")  # GoHighLevel's location keeps the clinic's clock
        # Every calendar asked about belongs to the location it is saved with, unless a test says otherwise.
        self.calendar_owner = AsyncMock(side_effect=lambda **asked: asked["account_ref"])
        self.wake = AsyncMock()
        self.caches = {name: AsyncMock() for name in (
            "invalidate_dso_clinic_list_cache", "invalidate_hot_sync_log_cache", "invalidate_billing_scope",
            "invalidate_dashboards")}
        practice = MagicMock(side_effect=lambda clinic, keys=None: MagicMock(check_keys=self.check_keys))
        for active in (patch.object(clinic_settings, "practice_system_for", practice),
                       patch.object(GhlCrm, "account_timezone", self.crm_timezone),
                       patch.object(GhlCrm, "calendar_account", self.calendar_owner),
                       patch.object(line_queue, "wake_clinic", self.wake),
                       patch.object(clinic_line, "invalidate_dso_clinic_list_cache", AsyncMock()),
                       *(patch.object(clinic_settings, name, mock) for name, mock in self.caches.items())):
            active.start()
            self.addCleanup(active.stop)
        self.practice_system_for = practice

    async def log(self, clinic=None):
        """The clinic's log, oldest first: (who, summary, result)."""
        rows = (await self.db.scalars(select(Audit_logs).where(
            Audit_logs.clinic_id == (clinic or self.harbour).id, Audit_logs.shown.is_(True))
            .order_by(Audit_logs.created_at))).all()
        return [(row.actor_name, row.summary, row.status) for row in rows]

    async def everything_logged(self) -> str:
        """Every audit row, details decrypted: for checking that no key is in any of them."""
        rows = (await self.db.scalars(select(Audit_logs))).all()
        return json.dumps([[row.summary, row.target, decode_json_secret(row.details["encrypted"])] for row in rows])

    def connection(self, kind, clinic=None):
        return (clinic or self.harbour).connection(kind)

    async def page(self, user, clinic=None):
        return await routes.get_clinic_settings((clinic or self.harbour).id, current_user=user, db=self.db)

    async def save_dental_keys(self, user=None, clinic=None, developer="new-developer", customer="new-customer"):
        return await routes.change_dental_keys((clinic or self.harbour).id,
                                               dental_keys_in(developer_key=developer, customer_key=customer),
                                               current_user=user or self.kemi, db=self.db)

    async def save_crm(self, api_key="new-crm-key", location="location", calendar="calendar", user=None):
        return await routes.change_crm_connection(
            self.harbour.id, crm_connection_in(api_key=api_key, location_id=location, calendar_id=calendar),
            current_user=user or self.kemi, db=self.db)

    async def change(self, user=None, clinic=None, **details):
        await routes.change_clinic_details((clinic or self.harbour).id, clinic_details_in(**details),
                                           current_user=user or self.kemi, db=self.db)

    async def rotate(self, user=None):
        return await routes.rotate_webhook_secret(self.harbour.id, current_user=user or self.kemi, db=self.db)


class WhoSeesAndChangesSettingsTests(SettingsTestCase):
    async def test_the_whole_team_sees_the_page_and_only_admins_and_managers_may_change_it(self):
        self.assertFalse((await self.page(self.sade))["can_edit"])
        self.assertTrue((await self.page(self.kemi))["can_edit"])
        with self.assertRaises(HTTPException) as refused:
            await self.save_dental_keys(user=self.sade)
        self.assertEqual(refused.exception.status_code, 403)
        self.check_keys.assert_not_awaited()

    async def test_the_whole_team_sees_the_webhook_secret_and_only_admins_and_managers_rotate_it(self):
        # The owner's decision of 2026-12-06: every member may open the webhook setup page,
        # secret included; each view is still in the clinic's log.
        secret = decode_secret(self.connection("crm").webhook_secret)
        config = await self.webhook_config(self.sade)
        self.assertEqual(config["header_value"], secret)
        self.assertEqual(await self.log(), [("sade", "Viewed the webhook secret", "success")])
        with self.assertRaises(HTTPException) as refused:
            await self.rotate_as(self.sade)
        self.assertEqual(refused.exception.status_code, 403)
        self.assertEqual(decode_secret(self.connection("crm").webhook_secret), secret)

    async def test_the_dso_owner_neither_sees_nor_changes_a_clinics_settings(self):
        for attempt in (self.page(self.tola), self.save_dental_keys(user=self.tola), self.rotate_as(self.tola),
                        self.webhook_config(self.tola)):
            with self.subTest(), self.assertRaises(HTTPException) as refused:
                await attempt
            self.assertEqual(refused.exception.status_code, 403)

    async def webhook_config(self, user):
        return await webhook_config_routes.get_clinic_webhook_config(self.harbour.id, current_user=user, db=self.db)

    async def rotate_as(self, user):
        return await self.rotate(user)

    async def test_a_switched_off_clinics_settings_cannot_change(self):
        self.harbour.is_disabled = True
        await self.db.commit()
        secret = self.connection("crm").webhook_secret
        for attempt in (self.save_dental_keys(), self.rotate()):
            with self.subTest(), self.assertRaises(PermissionDenied):
                await attempt
        self.check_keys.assert_not_awaited()
        self.assertEqual(self.connection("crm").webhook_secret, secret)


class SwitchedOffWhileTheProviderIsAskedTests(SettingsTestCase):
    """Codex, 2026-12-06: "switched on?" was checked before the provider was asked, and not again
    before saving, so a clinic the DSO switched off meanwhile still got the change. Now the clinic
    is read again, locked until the save commits, and checked again."""

    async def switch_off(self, **_):
        # The DSO, in another request, while the provider is being asked.
        await self.db.execute(update(RegisteredClinics).where(RegisteredClinics.id == self.harbour.id)
                              .values(is_disabled=True).execution_options(synchronize_session=False))
        await self.db.commit()
        return "UTC"

    async def saved(self, column, kind="crm"):
        return await self.db.scalar(select(column).where(ClinicIntegrations.clinic_id == self.harbour.id,
                                                         ClinicIntegrations.kind == kind))

    async def test_dental_keys(self):
        old = await self.saved(ClinicIntegrations.credentials, "practice")
        self.check_keys.side_effect = self.switch_off
        with self.assertRaises(PermissionDenied):
            await self.save_dental_keys()
        self.assertEqual(await self.saved(ClinicIntegrations.credentials, "practice"), old)
        self.assertEqual(await self.log(), [])

    async def test_the_crm_connection(self):
        self.crm_timezone.side_effect = self.switch_off
        with self.assertRaises(PermissionDenied):
            await self.save_crm(location="another-location")
        self.assertEqual(await self.saved(ClinicIntegrations.account_ref), "location")
        self.assertEqual(await self.log(), [])

    async def test_the_timezone(self):
        self.crm_timezone.side_effect = self.switch_off
        with self.assertRaises(PermissionDenied):
            await self.change(clinic_timezone="Etc/UTC")  # the CRM's clock: only being switched off stops it
        self.assertEqual(await self.db.scalar(select(RegisteredClinics.clinic_timezone).where(
            RegisteredClinics.id == self.harbour.id)), "UTC")
        self.assertEqual(await self.log(), [])

    async def test_the_clinic_is_locked_until_the_save_commits(self):
        # SQLite has no row locks: what is checked here is that the save asks for one, so a DSO
        # switching the clinic off at that moment waits for the save to finish.
        with patch.object(self.db, "get", wraps=self.db.get) as get:
            await self.save_dental_keys()
            await self.save_crm(location="another-location")
            await self.change(clinic_timezone="Etc/UTC")
        locked = [call for call in get.call_args_list
                  if call.args[0] is RegisteredClinics and call.kwargs.get("with_for_update")]
        self.assertEqual(len(locked), 3)


class KeysAreNeverShownTests(SettingsTestCase):
    async def test_the_page_shows_who_changed_the_keys_and_when_never_the_keys(self):
        await self.save_dental_keys()
        page = await self.page(self.sade)
        shown = json.dumps(page, default=str)
        practice = self.connection("practice")
        for secret in ("new-developer", "new-customer", "key", *practice.credentials.values(),
                       *self.connection("crm").credentials.values(), self.connection("crm").webhook_secret,
                       decode_secret(self.connection("crm").webhook_secret)):
            self.assertNotIn(f'"{secret}"', shown)
        self.assertEqual(page["dental_system"]["keys_changed_by"], {"name": "kemi", "email": "kemi@clinic.example"})
        self.assertTrue(page["dental_system"]["keys_saved"])
        self.assertIsNotNone(page["dental_system"]["keys_changed_at"])
        self.assertEqual(page["crm"]["location_id"], "location")

    async def test_keys_set_before_the_page_existed_show_no_name(self):
        self.assertIsNone((await self.page(self.kemi))["dental_system"]["keys_changed_by"])


class DentalKeysTests(SettingsTestCase):
    async def test_keys_the_dental_system_refuses_are_not_saved(self):
        before = dict(self.connection("practice").credentials)
        self.check_keys.side_effect = OpenDentalAuthError("rejected")
        with self.assertRaises(InvalidRequest) as refused:
            await self.save_dental_keys()
        self.assertIn("OpenDental refused these keys", str(refused.exception))
        await self.db.refresh(self.connection("practice"))
        self.assertEqual(self.connection("practice").credentials, before)
        self.assertEqual(await self.log(), [("kemi", "Tried to change the OpenDental keys: OpenDental refused them",
                                             "refused")])

    async def test_accepted_keys_are_saved_encrypted_with_who_changed_them(self):
        answer = await self.save_dental_keys()
        self.assertEqual((answer["checked"], answer["sync_restarted"]), (True, False))
        practice = self.connection("practice")
        self.assertEqual({name: decode_secret(value) for name, value in practice.credentials.items()},
                         {"developer_key": "new-developer", "customer_key": "new-customer"})
        self.assertNotIn("new-developer", json.dumps(practice.credentials))
        self.assertEqual(practice.keys_changed_by, self.kemi.id)
        # Checked with the new keys, not the saved ones.
        self.assertEqual(self.practice_system_for.call_args.kwargs["keys"],
                         {"developer_key": "new-developer", "customer_key": "new-customer"})
        self.assertEqual(await self.log(), [("kemi", "Changed the OpenDental keys", "success")])
        self.assertNotIn("new-developer", await self.everything_logged())
        self.caches["invalidate_dso_clinic_list_cache"].assert_awaited_with(dso_id=self.dso.id)

    async def test_keys_are_saved_unchecked_when_the_dental_system_cannot_answer(self):
        self.check_keys.side_effect = OpenDentalUnavailableError("down")
        answer = await self.save_dental_keys()
        self.assertFalse(answer["checked"])
        self.assertIn("could not be asked", answer["message"])
        self.assertEqual(decode_secret(self.connection("practice").credentials["developer_key"]), "new-developer")
        self.assertEqual(await self.log(), [("kemi", "Changed the OpenDental keys (OpenDental could not check them)",
                                             "success")])

    async def test_new_keys_restart_a_line_waiting_for_them(self):
        self.harbour.od_health_status, self.harbour.practice_key_checks = KEYS_REJECTED, KEY_CHECKS
        await self.db.commit()
        answer = await self.save_dental_keys()
        self.assertTrue(answer["sync_restarted"])
        self.assertIsNone(self.harbour.od_health_status)
        self.wake.assert_awaited_once_with(self.harbour.id)
        self.assertEqual(await self.log(), [("kemi", "Changed the OpenDental keys", "success"),
                                            ("kemi", "Restarted syncing after new OpenDental keys", "success")])

    async def test_new_keys_and_the_restart_are_saved_together(self):
        # Codex, 2026-12-06: saved in two commits, a stop between them left the new keys saved
        # and the line waiting for new keys for good (the recovery sweep skips such a clinic).
        self.harbour.od_health_status, self.harbour.practice_key_checks = KEYS_REJECTED, KEY_CHECKS
        await self.db.commit()
        clinic_id, old = self.harbour.id, dict(self.connection("practice").credentials)
        real = clinic_settings.restart_after_new_keys

        def restart_then_stop(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError("the server stopped")
        with patch.object(clinic_settings, "restart_after_new_keys", restart_then_stop), self.assertRaises(RuntimeError):
            await self.save_dental_keys()
        await self.db.rollback()
        saved = await self.db.scalar(select(ClinicIntegrations.credentials).where(
            ClinicIntegrations.clinic_id == clinic_id, ClinicIntegrations.kind == "practice"))
        status = await self.db.scalar(select(RegisteredClinics.od_health_status).where(RegisteredClinics.id == clinic_id))
        self.assertEqual((saved, status), (old, KEYS_REJECTED))  # neither, rather than one without the other
        self.wake.assert_not_awaited()

    async def test_a_line_that_stopped_for_the_old_keys_during_the_check_restarts(self):
        # The line rejects the old keys while the new ones are being checked: what it wrote is
        # read again after the check, so the new keys restart it.
        async def line_rejects_old_keys():
            await self.db.execute(update(RegisteredClinics).where(RegisteredClinics.id == self.harbour.id)
                                  .values(od_health_status=KEYS_REJECTED, practice_key_checks=KEY_CHECKS)
                                  .execution_options(synchronize_session=False))  # as another session would
            await self.db.commit()
        self.check_keys.side_effect = line_rejects_old_keys
        answer = await self.save_dental_keys()
        self.assertTrue(answer["sync_restarted"])
        self.assertIsNone(await self.db.scalar(select(RegisteredClinics.od_health_status).where(
            RegisteredClinics.id == self.harbour.id)))
        self.wake.assert_awaited_once_with(self.harbour.id)

    async def test_a_line_that_is_not_waiting_is_left_alone(self):
        await self.save_dental_keys()
        self.wake.assert_not_awaited()

    async def test_a_clinic_without_connections_gets_them_from_the_page(self):
        # Registered by the previous code between the migration and the deploy.
        for row in list(self.harbour.integrations):
            self.harbour.integrations.remove(row)
        await self.db.commit()
        self.assertTrue(has_invalid_clinic_config(self.harbour))
        await self.save_dental_keys()
        await self.save_crm()
        await self.rotate()
        self.assertFalse(has_invalid_clinic_config(self.harbour))
        self.assertEqual(self.connection("practice").provider, "opendental")
        self.assertEqual((self.connection("crm").provider, self.connection("crm").account_ref), ("ghl", "location"))


class CrmConnectionTests(SettingsTestCase):
    async def test_a_key_the_crm_refuses_is_not_saved(self):
        self.crm_timezone.side_effect = GhlAuthError("rejected")
        with self.assertRaises(InvalidRequest) as refused:
            await self.save_crm(location="loc-2")
        self.assertIn("GoHighLevel refused this key for location loc-2", str(refused.exception))
        self.assertEqual(decode_secret(self.connection("crm").credentials["api_key"]), "key")
        self.assertEqual(self.connection("crm").account_ref, "location")
        self.assertEqual(await self.log(), [("kemi", "Tried to change the GoHighLevel connection: GoHighLevel refused "
                                                     "the key for location loc-2", "refused")])

    async def test_a_location_the_crm_does_not_have_is_not_saved(self):
        self.crm_timezone.side_effect = GhlRequestError("no such location")
        with self.assertRaises(InvalidRequest) as refused:
            await self.save_crm(location="loc-404")
        self.assertIn("has no location loc-404", str(refused.exception))
        self.assertEqual(self.connection("crm").account_ref, "location")

    async def test_a_new_location_calendar_and_key_are_saved_together_and_the_webhook_secret_stays(self):
        secret = self.connection("crm").webhook_secret
        answer = await self.save_crm(location="loc-2", calendar="cal-2")
        self.assertTrue(answer["checked"])
        self.crm_timezone.assert_awaited_once_with(api_key="new-crm-key", account_ref="loc-2")
        self.calendar_owner.assert_awaited_once_with(api_key="new-crm-key", account_ref="loc-2", calendar_ref="cal-2")
        crm = self.connection("crm")
        self.assertEqual((decode_secret(crm.credentials["api_key"]), crm.account_ref,
                          decode_secret(crm.credentials["calendar_id"])), ("new-crm-key", "loc-2", "cal-2"))
        self.assertNotEqual(crm.credentials["calendar_id"], "cal-2")  # kept encrypted, as at registration
        self.assertEqual(crm.webhook_secret, secret)
        self.assertEqual(await self.log(), [("kemi", "Changed the GoHighLevel location from location to loc-2, "
                                                     "calendar from calendar to cal-2 and key", "success")])
        self.assertNotIn("new-crm-key", await self.everything_logged())
        self.assertEqual((await self.page(self.sade))["crm"]["calendar_id"], "cal-2")

    async def test_only_what_changed_is_named(self):
        await self.save_crm()
        await self.save_crm(api_key="new-crm-key", calendar="cal-2")
        self.assertEqual(await self.log(), [("kemi", "Changed the GoHighLevel key", "success"),
                                            ("kemi", "Changed the GoHighLevel calendar from calendar to cal-2", "success")])

    async def test_saving_the_same_connection_again_changes_nothing(self):
        changed_at = self.connection("crm").keys_changed_at
        answer = await self.save_crm(api_key="key")
        self.assertEqual(answer["message"], "Nothing changed.")
        self.assertEqual((await self.log(), self.connection("crm").keys_changed_at), ([], changed_at))

    async def test_a_calendar_of_another_location_is_not_saved(self):
        self.calendar_owner.side_effect = None
        self.calendar_owner.return_value = "someone-else"
        with self.assertRaises(InvalidRequest) as refused:
            await self.save_crm(location="loc-2", calendar="cal-9")
        self.assertIn("Calendar cal-9 belongs to another GoHighLevel location, not loc-2", str(refused.exception))
        self.assertEqual((self.connection("crm").account_ref, decode_secret(self.connection("crm").credentials["calendar_id"])),
                         ("location", "calendar"))
        self.assertEqual(await self.log(), [("kemi", "Tried to change the GoHighLevel connection: calendar cal-9 "
                                                     "belongs to another location", "refused")])

    async def test_a_calendar_the_crm_does_not_have_is_not_saved(self):
        self.calendar_owner.side_effect = GhlNotFoundError("no such calendar")
        with self.assertRaises(InvalidRequest) as refused:
            await self.save_crm(calendar="cal-404")
        self.assertIn("has no calendar cal-404", str(refused.exception))
        self.assertEqual(decode_secret(self.connection("crm").credentials["calendar_id"]), "calendar")

    async def test_an_unclear_answer_about_the_calendar_saves_it_unchecked(self):
        # The key worked for the location; GoHighLevel's other answers about a calendar are not
        # documented, so none of them refuses a calendar that may well be right.
        for answer in (GhlRequestError("400"), GhlAuthError("no calendar scope"), GhlNotReachedError("down"), None):
            with self.subTest(answer=answer):
                self.calendar_owner.side_effect = answer if isinstance(answer, Exception) else None
                self.calendar_owner.return_value = answer
                saved = await self.save_crm(calendar=f"cal-{type(answer).__name__}")
                self.assertFalse(saved["checked"])
                self.assertEqual(decode_secret(self.connection("crm").credentials["calendar_id"]),
                                 f"cal-{type(answer).__name__}")

    async def test_the_calendar_is_not_asked_about_when_the_location_could_not_be_checked(self):
        self.crm_timezone.side_effect = GhlNotReachedError("down")
        await self.save_crm(calendar="cal-2")
        self.calendar_owner.assert_not_awaited()

    async def test_a_location_on_another_clock_is_saved_with_a_warning(self):
        # Moving to a location on another clock means changing both; neither may block the other.
        self.crm_timezone.return_value = "America/Chicago"
        answer = await self.save_crm(location="loc-2")
        self.assertEqual(self.connection("crm").account_ref, "loc-2")
        self.assertIn("change the clinic's timezone to America/Chicago", answer["message"])

    async def test_saved_unchecked_when_the_crm_cannot_answer(self):
        self.crm_timezone.side_effect = GhlNotReachedError("down")
        answer = await self.save_crm()
        self.assertFalse(answer["checked"])
        self.assertEqual(decode_secret(self.connection("crm").credentials["api_key"]), "new-crm-key")


class FirstLoadWaitingForKeysTests(SettingsTestCase):
    """A clinic's first load waits for keys a system said are not correct (services.first_load):
    saving keys tests them again at once. One already copying, or done, is left as it is."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ring = AsyncMock()
        ring = patch.object(line_queue, "ring_first_load", self.ring)
        ring.start()
        self.addCleanup(ring.stop)

    async def started(self, stage):
        self.db.add(ClinicFirstLoad(clinic_id=self.harbour.id, stage=stage))
        await self.db.commit()

    async def load(self):
        return await self.db.scalar(select(ClinicFirstLoad).where(ClinicFirstLoad.clinic_id == self.harbour.id)
                                    .execution_options(populate_existing=True))

    async def test_new_dental_keys_test_it_again(self):
        await self.started("keys_wrong")
        await self.save_dental_keys()
        self.assertEqual((await self.load()).stage, "testing_keys")
        self.ring.assert_awaited_once_with(self.harbour.id)

    async def test_a_new_crm_key_tests_it_again(self):
        await self.started("keys_wrong")
        await self.save_crm()
        self.assertEqual((await self.load()).stage, "testing_keys")
        self.ring.assert_awaited_once_with(self.harbour.id)

    async def test_the_same_crm_key_saved_again_tests_it_again(self):
        await self.started("keys_wrong")  # set right in GoHighLevel itself, nothing to change here
        answer = await self.save_crm(api_key="key")
        self.assertEqual(answer["message"], "Nothing changed.")
        self.assertEqual((await self.load()).stage, "testing_keys")
        self.ring.assert_awaited_once_with(self.harbour.id)

    async def test_a_clinic_registered_before_starts_with_its_keys_saved_again(self):
        await self.save_dental_keys()
        self.assertEqual((await self.load()).stage, "testing_keys")
        self.ring.assert_awaited_once()

    async def test_one_copying_or_done_is_left_as_it_is(self):
        await self.started("loading")
        await self.save_dental_keys()
        self.assertEqual((await self.load()).stage, "loading")
        self.ring.assert_not_awaited()

    async def test_a_clinic_whose_first_load_is_done_is_not_started_again(self):
        self.connection("practice").first_load_done_at = datetime.now(timezone.utc)
        await self.db.commit()
        await self.save_dental_keys()
        self.assertIsNone(await self.load())
        self.ring.assert_not_awaited()

    async def test_the_page_shows_it(self):
        await self.started("keys_wrong")
        load = await self.load()
        load.problem = "OpenDental says the clinic's OpenDental keys are not correct."
        await self.db.commit()
        page = clinic_settings_out.model_validate(await self.page(self.sade))  # as the route answers it
        self.assertEqual((page.first_load.stage, page.first_load.message),
                         ("keys_wrong", "OpenDental says the clinic's OpenDental keys are not correct."))


class ChairMapTests(SettingsTestCase):
    async def test_a_new_chair_map_is_saved_and_logged(self):
        new = {"Scheduled": [{"calendar_id": "calendar", "operatories": [3]}],
               "Confirmed": [{"calendar_id": "other", "operatories": [4, 5]}]}
        await routes.change_chair_map(self.harbour.id, chair_map_in(chair_map=new), current_user=self.kemi, db=self.db)
        await self.db.refresh(self.harbour)
        self.assertEqual(self.harbour.operatory_calendar_map, new)
        self.assertEqual(await self.log(), [("kemi", "Changed the chair map", "success")])

    async def test_the_same_map_again_changes_nothing(self):
        await routes.change_chair_map(self.harbour.id, chair_map_in(chair_map=MAP), current_user=self.kemi, db=self.db)
        self.assertEqual(await self.log(), [])

    def test_a_map_registration_would_refuse_is_refused(self):
        for bad in ({}, {"Scheduled": []}, {"Scheduled": [{"calendar_id": "c", "operatories": [0]}]},
                    {"Scheduled": [{"calendar_id": " ", "operatories": [1]}]}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                chair_map_in(chair_map=bad)


class NameAndTimezoneTests(SettingsTestCase):
    async def test_a_rename_shows_the_old_and_new_name(self):
        await self.change(clinic_name="Harbour Point")
        self.assertEqual(self.harbour.clinic_name, "Harbour Point")
        self.assertEqual(await self.log(), [("kemi", "Renamed the clinic from Harbour to Harbour Point", "success")])
        self.caches["invalidate_hot_sync_log_cache"].assert_awaited_once_with(dso_id=self.dso.id, clinic_id=self.harbour.id)
        self.caches["invalidate_billing_scope"].assert_awaited_once_with(clinic_id=self.harbour.id, dso_id=self.dso.id)
        # Its Overview and its DSO's show the name: both are built again.
        self.caches["invalidate_dashboards"].assert_awaited_once_with(clinic_id=self.harbour.id, dso_id=self.dso.id)

    async def test_a_stand_alone_owner_cannot_give_two_clinics_one_name(self):
        await self.clinic("Cove", owner=self.femi)
        with self.assertRaises(Conflict):
            await self.change(user=self.femi, clinic=self.lagoon, clinic_name="Cove")
        self.assertEqual(self.lagoon.clinic_name, "Lagoon")

    async def test_the_timezone_changes_to_the_clock_the_crm_keeps(self):
        self.crm_timezone.return_value = "America/New_York"
        await self.change(clinic_timezone="America/New_York")
        self.assertEqual(self.harbour.clinic_timezone, "America/New_York")
        self.crm_timezone.assert_awaited_once_with(api_key="key", account_ref="location")
        self.assertEqual(await self.log(), [("kemi", "Changed the timezone from UTC to America/New_York", "success")])

    async def test_a_timezone_the_crm_does_not_keep_is_refused(self):
        self.crm_timezone.return_value = "America/New_York"
        with self.assertRaises(InvalidRequest) as refused:
            await self.change(clinic_timezone="Africa/Lagos")
        self.assertIn("Choose America/New_York", str(refused.exception))
        self.assertEqual(self.harbour.clinic_timezone, "UTC")
        self.assertEqual(await self.log(), [("kemi", "Tried to change the timezone to Africa/Lagos: GoHighLevel keeps "
                                                     "this location's times in America/New_York", "refused")])

    async def test_the_timezone_changes_when_the_crm_cannot_say(self):
        self.crm_timezone.side_effect = GhlNotReachedError("down")
        await self.change(clinic_timezone="Africa/Lagos")
        self.assertEqual(self.harbour.clinic_timezone, "Africa/Lagos")

    def test_nothing_to_change_or_an_unknown_timezone_is_refused(self):
        for bad in ({}, {"clinic_timezone": "Mars/Base"}, {"clinic_name": " "}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                clinic_details_in(**bad)


class WebhookSecretTests(SettingsTestCase):
    """A new secret stops the old one at once: a secret still accepted after it is replaced is
    a way in. Until the new one is in the CRM's workflow, the CRM's webhooks are refused, so the
    whole team is told in the app (2026-12-06)."""

    PASTE = ("The old one has stopped working. Paste the new secret into your GoHighLevel workflow now, "
             "or appointments booked in GoHighLevel won't sync to OpenDental.")

    def accepted(self, secret) -> bool:
        """Whether GoHighLevel's adapter lets a webhook carrying this secret in now."""
        try:
            GhlCrm().check_sender(headers={"X-Webhook-Secret": secret}, body=b"{}",
                                  stored_secret=self.connection("crm").webhook_secret)
        except HTTPException:
            return False
        return True

    async def notices(self):
        """The clinic's webhook-secret notices, oldest first."""
        return (await self.db.scalars(select(SyncAlert).where(
            SyncAlert.clinic_id == self.harbour.id, SyncAlert.code == WEBHOOK_SECRET_CHANGED)
            .order_by(SyncAlert.created_at).execution_options(populate_existing=True))).all()

    async def told(self, notice) -> set[str]:
        """Who got the notice in the app, by name."""
        notified = (await self.db.scalars(select(UserNotification.user_id).where(
            UserNotification.alert_id == notice.id))).all()
        names = {user.id: name for name, user in (("kemi", self.kemi), ("sade", self.sade), ("tola", self.tola),
                                                   ("femi", self.femi))}
        return {names[user_id] for user_id in notified}

    async def test_a_new_secret_stops_the_old_one_at_once(self):
        old = decode_secret(self.connection("crm").webhook_secret)
        answer = await self.rotate()
        new = answer["header_value"]
        self.assertNotEqual(new, old)
        self.assertEqual((self.accepted(new), self.accepted(old)), (True, False))
        self.assertEqual(answer["message"], "The old secret has stopped working. Paste this one into your "
                                            "GoHighLevel workflow now: until you do, appointments booked in "
                                            "GoHighLevel won't sync to OpenDental.")
        self.assertNotIn("old_secret_works_until", answer)
        self.assertEqual(await self.log(), [("kemi", "Made a new webhook secret; the old one stopped working", "success")])
        logged = await self.everything_logged()
        self.assertNotIn(new, logged)
        self.assertNotIn(old, logged)

    async def test_the_whole_team_is_told_in_the_app_to_paste_it_into_the_crm(self):
        await self.rotate()
        [notice] = await self.notices()
        when = format_local(self.connection("crm").secret_changed_at, self.harbour.clinic_timezone)
        self.assertEqual(notice.message, f"kemi made a new webhook secret on {when}. {self.PASTE}")
        self.assertEqual((notice.audience, notice.resolved_at), ("clinic", None))
        self.assertEqual(await self.told(notice), {"kemi", "sade"})  # staff too; not Tola, the DSO's owner
        page = await notification_service.list_notifications(self.db, user_id=self.sade.id, unread_only=True, limit=10)
        self.assertEqual([(item.problem, item.message) for item in page.items], [(WEBHOOK_SECRET_CHANGED, notice.message)])
        # In the app only: nobody is emailed.
        self.assertIsNone(await self.db.scalar(select(AlertEmail.id).where(AlertEmail.alert_id == notice.id)))
        self.assertIsNone(notice.email_error)

    async def test_the_notice_names_the_clinics_own_crm_and_dental_system(self):
        # Nothing in it is fixed: both names come from what the clinic registered with.
        from app.integrations.crm import registry as crm_registry
        from app.integrations.practice import registry as practice_registry
        self.harbour.crm_type = self.connection("crm").provider = "hubspot"  # as registration saves both
        self.connection("practice").provider = "dentrix"
        await self.db.commit()
        hubspot = MagicMock(display_name="HubSpot")
        dentrix = MagicMock()
        dentrix.name = "Dentrix"
        with patch.dict(crm_registry._ADAPTERS, {"hubspot": hubspot}), \
             patch.dict(practice_registry._SYSTEMS, {"dentrix": dentrix}):
            answer = await self.rotate()
            page = await self.page(self.kemi)
        [notice] = await self.notices()
        self.assertTrue(notice.message.endswith("Paste the new secret into your HubSpot workflow now, or appointments "
                                                "booked in HubSpot won't sync to Dentrix."), notice.message)
        self.assertTrue(answer["message"].endswith("won't sync to Dentrix."), answer["message"])
        self.assertEqual((page["dental_system"]["provider"], page["dental_system"]["name"]), ("dentrix", "Dentrix"))
        self.assertEqual((page["crm"]["provider"], page["crm"]["name"]), ("hubspot", "HubSpot"))

    async def test_the_notice_closes_once_the_crm_sends_the_new_secret(self):
        await self.rotate()
        await crm_webhook_service.secret_accepted(self.db, self.harbour, self.connection("crm").webhook_secret)
        [notice] = await self.notices()
        self.assertIsNotNone(notice.resolved_at)
        # Later webhooks: nothing left to close.
        await crm_webhook_service.secret_accepted(self.db, self.harbour, self.connection("crm").webhook_secret)

    async def test_a_webhook_let_in_with_the_old_secret_does_not_close_the_new_notice(self):
        # Codex's race, 2026-12-06: a webhook checked against secret A just before Kemi rotates to
        # B must not close "paste B into the CRM": GoHighLevel still has A.
        checked_against = self.connection("crm").webhook_secret  # loaded when the webhook arrived
        await self.rotate()
        await crm_webhook_service.secret_accepted(self.db, self.harbour, checked_against)
        [notice] = await self.notices()
        self.assertIsNone(notice.resolved_at)

    async def test_each_new_secret_tells_the_team_again(self):
        await self.rotate()
        await notification_service.mark_all_read(self.db, user_id=self.sade.id)
        await self.rotate()
        first, second = await self.notices()
        self.assertIsNotNone(first.resolved_at)  # about a secret that is gone
        self.assertIsNone(second.resolved_at)
        self.assertEqual(await self.told(second), {"kemi", "sade"})
        page = await notification_service.list_notifications(self.db, user_id=self.sade.id, unread_only=True, limit=10)
        self.assertEqual(len(page.items), 1)

    async def test_the_secret_and_the_notice_are_saved_together(self):
        old, clinic_id = self.connection("crm").webhook_secret, self.harbour.id  # read before the rollback expires them
        with patch.object(sync_alerts, "_notify_team", AsyncMock(side_effect=RuntimeError("the database went away"))):
            with self.assertRaises(RuntimeError):
                await self.rotate()
        await self.db.rollback()
        saved = await self.db.scalar(select(ClinicIntegrations.webhook_secret).where(
            ClinicIntegrations.clinic_id == clinic_id, ClinicIntegrations.kind == "crm"))
        self.assertEqual(saved, old)
        self.assertIsNone(await self.db.scalar(select(Audit_logs.id).where(Audit_logs.clinic_id == clinic_id)))
        self.assertIsNone(await self.db.scalar(select(SyncAlert.id).where(SyncAlert.clinic_id == clinic_id)))

    async def test_the_page_and_the_webhook_config_follow_the_rotation(self):
        new = (await self.rotate())["header_value"]
        page = await self.page(self.kemi)
        self.assertNotIn("old_webhook_secret_works_until", page["crm"])
        self.assertEqual(page["crm"]["webhook_secret_changed_by"]["name"], "kemi")
        self.assertEqual(crm_webhook_service.webhook_config_for(self.harbour)["header_value"], new)


class SavedKeysTests(SettingsTestCase):
    async def test_the_registry_uses_the_saved_keys_or_the_keys_being_checked(self):
        from app.integrations.practice.registry import practice_system_for
        self.assertEqual(practice_system_for(self.harbour).client.headers["Authorization"], "ODFHIR key/key")
        checking = practice_system_for(self.harbour, keys={"developer_key": "dev", "customer_key": "cust"})
        self.assertEqual(checking.client.headers["Authorization"], "ODFHIR dev/cust")

    async def test_a_missing_or_unreadable_webhook_secret_makes_the_settings_incomplete(self):
        self.harbour.operatory_calendar_map = MAP
        self.assertFalse(has_invalid_clinic_config(self.harbour))
        for broken in (None, "not encrypted"):
            with self.subTest(broken=broken):
                self.connection("crm").webhook_secret = broken
                self.assertTrue(has_invalid_clinic_config(self.harbour))

    async def test_a_clinic_without_a_location_is_incomplete(self):
        self.connection("crm").account_ref = None
        self.assertTrue(has_invalid_clinic_config(self.harbour))

    async def test_a_clinic_without_a_calendar_is_incomplete(self):
        # Appointments from OpenDental are booked on it.
        crm = self.connection("crm")
        crm.credentials = {name: value for name, value in crm.credentials.items() if name != "calendar_id"}
        self.assertTrue(has_invalid_clinic_config(self.harbour))


class GhlCalendarTests(unittest.IsolatedAsyncioTestCase):
    def client(self, status, body=None):
        response = httpx.Response(status, json=body, request=httpx.Request("GET", "https://provider.invalid/calendars"))
        return MagicMock(request=AsyncMock(return_value=response))

    async def test_the_calendar_says_which_location_it_belongs_to(self):
        client = self.client(200, {"calendar": {"id": "cal-1", "locationId": "loc-1", "name": "Chairs"}})
        with patch("app.infrastructure.http_client.shared_client", return_value=client):
            owner = await GhlCrm().calendar_account(api_key="token", account_ref="loc-1", calendar_ref="cal-1")
        self.assertEqual(owner, "loc-1")
        method, url = client.request.call_args.args
        self.assertEqual((method, url), ("GET", "https://services.leadconnectorhq.com/calendars/cal-1"))
        self.assertEqual(client.request.call_args.kwargs["headers"]["Authorization"], "Bearer token")

    async def test_no_such_calendar_is_not_found_and_a_reply_without_a_location_says_nothing(self):
        with patch("app.infrastructure.http_client.shared_client", return_value=self.client(404)), \
             self.assertRaises(GhlNotFoundError):
            await GhlCrm().calendar_account(api_key="token", account_ref="loc-1", calendar_ref="cal-x")
        for body in ({}, {"calendar": {"id": "cal-1"}}, {"calendar": "cal-1"}):
            with self.subTest(body=body), patch("app.infrastructure.http_client.shared_client",
                                                return_value=self.client(200, body)):
                self.assertIsNone(await GhlCrm().calendar_account(api_key="t", account_ref="loc-1", calendar_ref="c"))


class OpenDentalKeyCheckTests(unittest.IsolatedAsyncioTestCase):
    def api(self):
        clinic = MagicMock(id=uuid4(), is_disabled=False, clinic_number=7)
        return openDentalApi(clinic, {"developer_key": "dev", "customer_key": "cust"})

    async def test_new_keys_are_checked_by_reading_the_clinics_chairs(self):
        client = MagicMock(request=AsyncMock(return_value=httpx.Response(
            200, json=[], request=httpx.Request("GET", "https://provider.invalid/operatories"))))
        with patch("app.infrastructure.http_client.shared_client", return_value=client):
            await OpenDentalPractice(self.api()).check_keys()
        method, url = client.request.call_args.args
        self.assertEqual((method, url), ("GET", "https://api.opendental.com/api/v1/operatories"))
        self.assertEqual(client.request.call_args.kwargs["params"], {"clinicnum": 7})
        self.assertEqual(client.request.call_args.kwargs["headers"]["Authorization"], "ODFHIR dev/cust")

    async def test_keys_opendental_refuses_are_credentials_rejected(self):
        client = MagicMock(request=AsyncMock(return_value=httpx.Response(
            401, request=httpx.Request("GET", "https://provider.invalid/operatories"))))
        with patch("app.infrastructure.http_client.shared_client", return_value=client), \
             self.assertRaises(CredentialsRejected):
            await OpenDentalPractice(self.api()).check_keys()
        self.assertEqual(client.request.await_count, 1)  # a person is waiting: asked once


if __name__ == "__main__":
    unittest.main()
