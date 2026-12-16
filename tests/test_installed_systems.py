"""A clinic whose dental system is installed on its server (Dentrix, Eaglesoft, Dentrix Enterprise,
reached through NexHealth; owner 2026-12-16): its settings page, our team's tool, and how its
changes are read.

1. The page shows one stage at a time: install (its IT, with the key), booked (on a session),
   chairs (connected: the clinic matches its chairs), live.
2. The install key shows in full until the clinic is connected, then its last four characters.
3. Our team hears of each thing to do through an internal alert, closed when it is done.
4. Matching the chairs saves the same chairs for every status, and the dentist of each calendar,
   and starts the first load.
5. Changes are read every few minutes from where the last read began; a read that fails leaves
   that place; once an hour, linked visits the system no longer has are taken as deleted.
"""
import unittest
from argparse import Namespace
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.controllers.workspaces import clinic_settings as routes
from app.infrastructure import line_queue
from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.practice.nexhealth.adapter import Chair, Dentist, NexHealthPractice
from app.integrations.practice.nexhealth.client import NexHealthNotFoundError, NexHealthUnavailableError
from app.models.entities import (
    Appointments, Audit_logs, ClinicFirstLoad, OutboundEmail, Patients, PracticeInstall, PracticeWrite, SyncAlert,
    UserNotification,
)
from app.schemas.api import (
    clinic_settings_out, install_ask_in, installed_chairs_in, installed_chairs_out, it_contact_in,
)
from app.security.encryption import decode_json_secret, decode_secret, encrypt_secret, hash_lookup
from app.services import clinic_settings, installed_settings, practice_polling, sync_alerts
from app.services.clinic_connections import encrypted
from app.services.clinic_time import zone
from app.services.errors import Conflict, InvalidRequest
from app.services.practice_sending import CONNECTED, PROBLEM
from test_clinic_team import ClinicTeamTestCase, setUpModule, tearDownModule  # noqa: F401  (the module's guards)
import tools.installed_systems as tool

KEY = "7F3K-Q9LM-2WXR-8HDP"
LINK = {"subdomain": "green-river", "location_id": "361482"}
CHAIRS = [Chair(328984, "OP1", "Hygiene 1", True), Chair(328985, "OP2", "OP2", True), Chair(328986, "OP3", "OP3", False)]
DENTISTS = [Dentist(544055329, "Albert Einstein"), Dentist(544055328, "Jonas Salk")]
CALENDARS = [("cal-hyg", "Hygiene"), ("cal-new", "New patients")]
CACHES = ("invalidate_dso_clinic_list_cache", "invalidate_hot_sync_log_cache", "invalidate_billing_scope",
          "invalidate_dashboards")


def _now():
    return datetime.now(timezone.utc)


class InstalledTestCase(ClinicTeamTestCase):
    """Harbour runs Dentrix on its own server; Sam Patel is its IT. Kemi is its admin, Sade staff."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        practice = self.harbour.connection("practice")
        practice.provider, practice.credentials = "dentrix", {}
        self.install = PracticeInstall(clinic_id=self.harbour.id, installer="clinic_it", it_name="Sam Patel",
                                       it_email="sam@it.example", it_phone="(555) 014-2290")
        self.db.add(self.install)
        await self.db.commit()
        self.chairs = AsyncMock(return_value=CHAIRS)
        self.dentists = AsyncMock(return_value=DENTISTS)
        self.calendars = AsyncMock(return_value=CALENDARS)
        self.rings = {name: AsyncMock() for name in ("ring_account_emails", "ring_first_load", "wake_clinic")}
        system = SimpleNamespace(chairs=self.chairs, dentists=self.dentists)
        for active in (patch.object(installed_settings, "practice_system_for", lambda clinic, keys=None: system),
                       patch.object(GhlCrm, "calendars", self.calendars),
                       *(patch.object(line_queue, name, ring) for name, ring in self.rings.items()),
                       *(patch.object(clinic_settings, name, AsyncMock()) for name in CACHES)):
            active.start()
            self.addCleanup(active.stop)

    async def page(self, user=None):
        return await routes.get_clinic_settings(self.harbour.id, current_user=user or self.kemi, db=self.db)

    async def key_saved(self):
        self.install.install_key, self.install.key_saved_at = encrypt_secret(KEY), _now()
        await self.db.commit()

    async def linked(self):
        self.harbour.connection("practice").credentials = encrypted(LINK)
        self.install.linked_at = _now()
        await self.db.commit()

    async def save_chairs(self, chairs, dentists, user=None):
        form = installed_chairs_in(chairs=[{"chair": chair, "calendar_id": calendar} for chair, calendar in chairs.items()],
                                   dentists=dentists)
        return await routes.save_chairs(self.harbour.id, form, current_user=user or self.kemi, db=self.db)

    async def log(self):
        rows = (await self.db.scalars(select(Audit_logs).where(Audit_logs.clinic_id == self.harbour.id,
                                                               Audit_logs.shown.is_(True))
                                      .order_by(Audit_logs.created_at))).all()
        return [row.summary for row in rows]

    async def open_alerts(self, code):
        return (await self.db.scalars(select(SyncAlert).where(SyncAlert.code == code, SyncAlert.resolved_at.is_(None))
                                      .execution_options(populate_existing=True))).all()

    async def emails(self, kind):
        return (await self.db.scalars(select(OutboundEmail).where(OutboundEmail.kind == kind))).all()


class StageTests(InstalledTestCase):
    async def test_the_page_walks_through_each_stage_in_turn(self):
        page = await self.page(self.sade)  # the whole team sees it
        clinic_settings_out.model_validate(page)
        install = page["install"]
        self.assertEqual((install["stage"], install["installer"], install["with_team"]), ("install", "clinic_it", False))
        self.assertEqual(install["it"], {"name": "Sam Patel", "email": "sam@it.example", "phone": "(555) 014-2290"})
        self.assertIsNone(install["install_key"])

        await self.key_saved()
        install = (await self.page())["install"]
        self.assertEqual((install["install_key"], install["install_key_end"]), (KEY, "8HDP"))

        await routes.ask_for_session(self.harbour.id, install_ask_in(note="Mornings"), current_user=self.kemi,
                                     db=self.db)
        self.assertEqual((await self.page())["install"]["stage"], "booked")

        await self.linked()
        install = (await self.page())["install"]
        self.assertEqual(install["stage"], "chairs")
        self.assertIsNone(install["install_key"])  # in full only until the clinic is connected
        self.assertEqual(install["install_key_end"], "8HDP")

        await self.save_chairs({328984: "cal-hyg"}, {"cal-hyg": 544055328})
        page = await self.page()
        clinic_settings_out.model_validate(page)
        self.assertEqual(page["install"]["stage"], "live")
        self.assertIsNotNone(page["install"]["chairs_matched_at"])

    async def test_dentrix_enterprise_is_installed_on_a_session_from_the_start(self):
        self.harbour.connection("practice").provider = "dentrix_enterprise"
        await self.db.commit()
        install = (await self.page())["install"]
        self.assertEqual((install["stage"], install["with_team"]), ("booked", True))

    async def test_an_open_dental_clinic_has_no_install(self):
        await self.role(self.kemi, self.lagoon, "admin")
        self.assertIsNone((await routes.get_clinic_settings(self.lagoon.id, current_user=self.femi, db=self.db))["install"])

    async def test_keys_a_computer_and_the_typed_chair_map_are_for_open_dental_only(self):
        for change in (clinic_settings.change_dental_keys(self.db, self.harbour, developer_key="d", customer_key="c",
                                                          by=self.kemi),
                       clinic_settings.change_computer_name(self.db, self.harbour, computer_name="SERVER", by=self.kemi),
                       clinic_settings.change_chair_map(self.db, self.harbour, chair_map={"Scheduled": []}, by=self.kemi)):
            with self.subTest(change.__name__), self.assertRaises(InvalidRequest) as refused:
                await change
            self.assertIn("Dentrix is connected through the sync program on the clinic's server", str(refused.exception))


class KeyAndContactTests(InstalledTestCase):
    async def test_the_key_is_emailed_to_the_clinics_it_and_logged(self):
        with self.assertRaises(Conflict):  # our team has not saved it yet
            await routes.email_install_key(self.harbour.id, current_user=self.kemi, db=self.db)
        await self.key_saved()
        answer = await routes.email_install_key(self.harbour.id, current_user=self.kemi, db=self.db)
        self.assertEqual(answer, {"message": "Sent to Sam Patel at sam@it.example."})
        [email] = await self.emails("install_key")
        data = decode_json_secret(email.data)
        self.assertEqual((email.to_email, data["key"], data["sender"], data["clinic"]),
                         ("sam@it.example", KEY, "kemi", "Harbour"))
        self.assertIsNotNone(self.install.key_emailed_at)
        self.rings["ring_account_emails"].assert_awaited()
        self.assertIn("Emailed the install key to Sam Patel (sam@it.example)", await self.log())

    async def test_staff_cannot_send_it_and_nobody_once_connected(self):
        await self.key_saved()
        with self.assertRaises(HTTPException) as refused:
            await routes.email_install_key(self.harbour.id, current_user=self.sade, db=self.db)
        self.assertEqual(refused.exception.status_code, 403)
        await self.linked()
        with self.assertRaises(Conflict):
            await routes.email_install_key(self.harbour.id, current_user=self.kemi, db=self.db)
        self.assertEqual(await self.emails("install_key"), [])

    async def test_the_it_contact_is_changed_and_logged(self):
        await routes.change_it_contact(self.harbour.id, it_contact_in(name=" Ada IT ", email="ada@it.example"),
                                       current_user=self.kemi, db=self.db)
        self.assertEqual((self.install.it_name, self.install.it_email, self.install.it_phone),
                         ("Ada IT", "ada@it.example", None))
        self.assertIn("Changed the IT contact to Ada IT (ada@it.example)", await self.log())
        with self.assertRaises(ValidationError):
            it_contact_in(name=" ", email="ada@it.example")


class AskingOurTeamTests(InstalledTestCase):
    async def test_a_new_install_tells_our_team_to_get_a_key(self):
        await installed_settings.new_install(self.db, self.harbour, self.install)
        [alert] = await self.open_alerts(installed_settings.KEY_NEEDED)
        self.assertEqual(alert.audience, sync_alerts.INTERNAL)
        self.assertIn("Harbour registered with Dentrix", alert.message)
        self.assertIn("FumiSync emails the key to its IT (Sam Patel, sam@it.example, (555) 014-2290)", alert.message)
        self.assertEqual((await self.db.scalars(select(UserNotification))).all(), [])  # nobody at the clinic

    async def test_a_session_asked_for_tells_our_team_who_to_call(self):
        await routes.ask_for_session(self.harbour.id, install_ask_in(note="Mornings, ask for Sam"),
                                     current_user=self.kemi, db=self.db)
        [alert] = await self.open_alerts(installed_settings.SESSION_ASKED)
        self.assertIn("Harbour (Dentrix) asks for an install session.", alert.message)
        self.assertIn("Sam Patel", alert.message)
        self.assertIn("Note: Mornings, ask for Sam", alert.message)
        self.assertIn("Asked FumiSync's team to install the sync program on a session", await self.log())

    async def test_no_session_without_an_it_contact_or_once_connected(self):
        self.install.it_email = None
        await self.db.commit()
        with self.assertRaises(Conflict):
            await installed_settings.ask_for_session(self.db, self.harbour, note=None, by=self.kemi)
        self.install.it_email = "sam@it.example"
        await self.linked()
        with self.assertRaises(Conflict):
            await installed_settings.ask_for_session(self.db, self.harbour, note=None, by=self.kemi)

    async def test_a_new_server_asks_for_a_new_key(self):
        await self.linked()
        answer = await routes.ask_for_new_key(self.harbour.id, install_ask_in(), current_user=self.kemi, db=self.db)
        self.assertIn("FumiSync's team sends a new install key to Sam Patel at sam@it.example", answer["message"])
        [alert] = await self.open_alerts(installed_settings.NEW_KEY_ASKED)
        self.assertIn("moves to a new server", alert.message)


class ChairTests(InstalledTestCase):
    async def choices(self, user=None):
        return await routes.chair_choices(self.harbour.id, current_user=user or self.sade, db=self.db)

    async def test_chairs_are_read_only_once_connected(self):
        with self.assertRaises(Conflict):
            await self.choices()
        with self.assertRaises(Conflict):
            await self.save_chairs({328984: "cal-hyg"}, {"cal-hyg": 544055328})
        self.chairs.assert_not_awaited()

    async def test_the_choices_are_the_systems_chairs_and_dentists_and_the_crms_calendars(self):
        await self.linked()
        choices = await self.choices()
        installed_chairs_out.model_validate(choices)
        self.assertEqual([(chair["code"], chair["name"], chair["calendar_id"]) for chair in choices["chairs"]],
                         [("OP1", "Hygiene 1", None), ("OP2", "OP2", None)])  # OP3 is switched off
        self.assertEqual(choices["dentists"], [{"id": 544055329, "name": "Albert Einstein"},
                                               {"id": 544055328, "name": "Jonas Salk"}])
        self.assertEqual(choices["calendars"], [{"id": "cal-hyg", "name": "Hygiene"},
                                                {"id": "cal-new", "name": "New patients"}])
        self.calendars.side_effect = NexHealthUnavailableError("GoHighLevel is down")  # any CRM failure
        self.assertIsNone((await self.choices())["calendars"])  # the page asks for calendar ids instead

    async def test_saving_maps_every_status_keeps_each_calendars_dentist_and_starts_the_first_load(self):
        await self.linked()
        answer = await self.save_chairs({328985: "cal-new", 328984: "cal-hyg"},
                                        {"cal-hyg": 544055328, "cal-new": 544055329, "cal-unused": 544055328})
        self.assertTrue(answer["started"])
        rows = [{"calendar_id": "cal-hyg", "operatories": [328984]}, {"calendar_id": "cal-new", "operatories": [328985]}]
        self.assertEqual(self.harbour.operatory_calendar_map, {"Scheduled": rows, "Broken": rows, "Complete": rows})
        self.assertEqual(self.harbour.connection("practice").dentists, {"cal-hyg": 544055328, "cal-new": 544055329})
        load = await self.db.scalar(select(ClinicFirstLoad).where(ClinicFirstLoad.clinic_id == self.harbour.id))
        self.assertEqual(load.stage, "testing_keys")
        self.rings["ring_first_load"].assert_awaited_once_with(self.harbour.id)
        self.assertIn("Matched 2 Dentrix chairs to GoHighLevel calendars", await self.log())
        chosen = {chair["code"]: chair["calendar_id"] for chair in (await self.choices())["chairs"]}
        self.assertEqual(chosen, {"OP1": "cal-hyg", "OP2": "cal-new"})

    async def test_a_switched_off_chair_still_mapped_is_listed_so_it_can_be_taken_off(self):
        await self.linked()
        self.chairs.return_value = [Chair(328984, "OP1", "Hygiene 1", True), Chair(328986, "OP3", "OP3", True)]
        await self.save_chairs({328986: "cal-hyg"}, {"cal-hyg": 544055328})
        self.chairs.return_value = CHAIRS  # OP3 switched off since
        listed = [(chair["code"], chair["active"]) for chair in (await self.choices())["chairs"]]
        self.assertEqual(listed, [("OP1", True), ("OP2", True), ("OP3", False)])

    async def test_choices_the_systems_do_not_have_are_refused(self):
        await self.linked()
        for chairs, dentists in (({328984: "cal-hyg"}, {}),                       # no dentist for the calendar
                                 ({999: "cal-hyg"}, {"cal-hyg": 544055328}),       # no such chair
                                 ({328984: "cal-hyg"}, {"cal-hyg": 1}),            # no such dentist
                                 ({328984: "cal-gone"}, {"cal-gone": 544055328})):  # no such calendar
            with self.subTest(chairs=chairs, dentists=dentists), self.assertRaises(InvalidRequest):
                await self.save_chairs(chairs, dentists)
        self.assertFalse(self.harbour.operatory_calendar_map)  # nothing saved
        with self.assertRaises(HTTPException) as refused:
            await self.save_chairs({328984: "cal-hyg"}, {"cal-hyg": 544055328}, user=self.sade)
        self.assertEqual(refused.exception.status_code, 403)

    async def test_saved_unchecked_when_the_dental_system_cannot_answer(self):
        await self.linked()
        self.chairs.side_effect = NexHealthUnavailableError("Dentrix is down")
        answer = await self.save_chairs({328984: "cal-hyg"}, {"cal-hyg": 544055328})
        self.assertTrue(answer["started"])

    def test_the_form_needs_one_calendar_and_each_chair_once(self):
        for chairs in ([{"chair": 1, "calendar_id": ""}], [{"chair": 1, "calendar_id": "a"}, {"chair": 1, "calendar_id": "b"}],
                       [{"chair": 0, "calendar_id": "a"}]):
            with self.subTest(chairs), self.assertRaises(ValidationError):
                installed_chairs_in(chairs=chairs, dentists={"a": 1})
        form = installed_chairs_in(chairs=[{"chair": 1, "calendar_id": " a "}, {"chair": 2}], dentists={" a ": 5})
        self.assertEqual((form.chosen(), form.dentists), ({1: "a"}, {"a": 5}))


class StaffToolTests(InstalledTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        @asynccontextmanager
        async def same_session():
            yield self.db

        for active in (patch.object(tool, "AsyncSessionLocal", same_session),
                       patch.object(tool.line_queue, "ring_account_emails", self.rings["ring_account_emails"])):
            active.start()
            self.addCleanup(active.stop)

    async def test_save_key_keeps_it_encrypted_emails_the_it_and_closes_the_alert(self):
        await installed_settings.new_install(self.db, self.harbour, self.install)
        with patch.object(tool.getpass, "getpass", return_value=f"  {KEY} "):
            self.assertEqual(await tool.save_key(Namespace(clinic=self.harbour.id, by="Ayo", no_email=False)), 0)
        self.assertEqual(decode_secret(self.install.install_key), KEY)
        [email] = await self.emails("install_key")
        self.assertEqual((email.to_email, decode_json_secret(email.data)["sender"]), ("sam@it.example", None))
        self.assertEqual(await self.open_alerts(installed_settings.KEY_NEEDED), [])
        self.assertIn("FumiSync's team saved the server's install key and emailed it to Sam Patel (sam@it.example)",
                      await self.log())

    async def test_a_key_for_a_session_install_is_not_emailed(self):
        self.install.installer = "fumisync"
        await self.db.commit()
        with patch.object(tool.getpass, "getpass", return_value=KEY):
            await tool.save_key(Namespace(clinic=self.harbour.id, by="Ayo", no_email=False))
        self.assertEqual(await self.emails("install_key"), [])

    async def test_book_takes_the_clinics_own_time_and_closes_the_ask(self):
        self.harbour.clinic_timezone = "America/New_York"
        await self.db.commit()
        await installed_settings.ask_for_session(self.db, self.harbour, note=None, by=self.kemi)
        await tool.book(Namespace(clinic=self.harbour.id, at="2026-12-18 10:00", by="Ayo"))
        self.assertEqual(self.install.session_at.astimezone(timezone.utc).replace(tzinfo=None),
                         datetime(2026, 12, 18, 15, 0))
        self.assertEqual(await self.open_alerts(installed_settings.SESSION_ASKED), [])

    async def test_link_checks_the_location_then_tells_the_clinic(self):
        location = {"id": 361482, "tz": "UTC", "name": "Green River Dental"}

        class FakeApi:
            def __init__(self, clinic, keys, *, system, allow_switched_off=False):
                self.keys = keys

            async def location(self, **_):
                return location

            async def sync_status(self):
                return [{"read_status": "green", "write_status": "green"}]

        with patch.object(tool, "NexHealthApi", FakeApi):
            location["tz"] = "America/Chicago"  # another clock than the clinic's: refused
            self.assertEqual(await tool.link(Namespace(clinic=self.harbour.id, by="Ayo", **_link_args())), 1)
            self.assertIsNone(self.install.linked_at)
            location["tz"] = "UTC"
            self.assertEqual(await tool.link(Namespace(clinic=self.harbour.id, by="Ayo", **_link_args())), 0)
        self.assertIsNotNone(self.install.linked_at)
        self.assertEqual(installed_settings.stage_of(self.harbour, self.install), installed_settings.CHAIRS)
        bells = (await self.db.scalars(select(UserNotification).where(UserNotification.kind == "dental_server_connected"))).all()
        self.assertEqual({bell.user_id for bell in bells}, {self.kemi.id, self.sade.id})
        [email] = await self.emails("dental_server_connected")
        self.assertEqual(email.to_email, "kemi@clinic.example")
        self.assertIn("Connected the clinic's Dentrix server", await self.log())


def _link_args():
    return {"subdomain": LINK["subdomain"], "location": int(LINK["location_id"])}


# ------------------------------------------------------------------ reading the changes

class FakeNexHealth:
    """The client part the polling uses."""
    location_id = 361482

    def __init__(self):
        self.down = False
        self.reads = []
        self.changed = []           # rows the change reads answer
        self.window = []            # rows the hourly whole read answers
        self.alone = {}             # appointment id -> row; missing ones are gone (404)
        self.status = [{"read_status": "green", "write_status": "green"}]

    async def appointments(self, start, end, *, pages, updated_since=None, **_):
        if self.down:
            raise NexHealthUnavailableError("Dentrix could not be reached")
        self.reads.append(updated_since)
        return self.changed if updated_since is not None else self.window

    async def appointment(self, appointment_id):
        if appointment_id not in self.alone:
            raise NexHealthNotFoundError("Appointment not found")
        return self.alone[appointment_id]

    async def sync_status(self):
        return self.status


class PollingTests(InstalledTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.linked()
        self.loaded = _now() - timedelta(hours=1)
        practice = self.harbour.connection("practice")
        practice.first_load_done_at = practice.changes_owed_from = self.loaded
        await self.db.commit()
        self.nexhealth = FakeNexHealth()
        self.accept = AsyncMock()
        self.whole_read_due = AsyncMock(return_value=False)
        system = NexHealthPractice(self.nexhealth, tz=zone("UTC"), dentists={})
        system.name = "Dentrix"
        for active in (patch.object(practice_polling, "practice_system_for", lambda clinic: system),
                       patch.object(practice_polling, "accept_practice_changes", self.accept),
                       patch.object(practice_polling, "_whole_read_due", self.whole_read_due)):
            active.start()
            self.addCleanup(active.stop)

    def events(self):
        return [event for call in self.accept.await_args_list for event in call.kwargs["events"]]

    async def test_changes_are_read_from_where_the_last_read_began(self):
        self.nexhealth.changed = [{"id": 1850853409}]
        before = _now()
        outcome = await practice_polling.read_changes(self.db, self.harbour.id)
        self.assertTrue(outcome.connected)
        self.assertEqual(self.nexhealth.reads, [self.loaded - practice_polling.READ_OVERLAP])
        self.assertEqual(self.events(), [{"appointment": {"id": 1850853409}, "timezone": "UTC"}])
        practice = self.harbour.connection("practice")
        self.assertGreaterEqual(practice.changes_owed_from.replace(tzinfo=timezone.utc), before)
        self.assertIsNotNone(practice.changes_connected_at)
        self.assertEqual(practice_polling.status(self.harbour)["status"], CONNECTED)
        # Read again at once: not due yet.
        self.assertIsNone(await practice_polling.read_changes(self.db, self.harbour.id))

    async def test_a_read_that_fails_leaves_its_place_and_is_tried_again_later(self):
        self.nexhealth.down = True
        outcome = await practice_polling.read_changes(self.db, self.harbour.id)
        self.assertIsNone(outcome.connected)
        practice = self.harbour.connection("practice")
        self.assertEqual(practice.changes_owed_from.replace(tzinfo=timezone.utc), self.loaded)
        self.assertGreater(practice.changes_check_at.replace(tzinfo=timezone.utc),
                           _now() + practice_polling.RETRY_AFTER - timedelta(minutes=1))
        self.accept.assert_not_awaited()

    async def test_the_read_leaves_what_fumisync_sent_to_nexhealths_word(self):
        # Owner, 2026-12-16: what became of a booking sent is NexHealth's webhook message alone.
        # Long past its visit's time with no word, it is not looked for, nor called failed.
        long_ago = _now() - timedelta(hours=6)
        write = PracticeWrite(id=uuid4(), clinic_id=self.harbour.id, kind="create", apt_num=1850853409,
                              sent={"start": "x", "end": "x", "chair": None, "cancelled": False},
                              starts_at=long_ago, sent_at=long_ago, state="pending", resends=0)
        self.db.add(write)
        await self.db.commit()
        self.nexhealth.alone = {1850853409: {"id": 1850853409, "foreign_id": None}}
        self.nexhealth.appointment = AsyncMock(side_effect=self.nexhealth.appointment)
        await practice_polling.read_changes(self.db, self.harbour.id)
        self.nexhealth.appointment.assert_not_awaited()
        await self.db.refresh(write)
        self.assertEqual(write.state, "pending")
        self.assertEqual((await self.db.scalars(select(UserNotification))).all(), [])

    async def test_a_server_that_stopped_reading_shows_on_the_page(self):
        self.nexhealth.status = [{"read_status": "red", "write_status": "green", "read_status_at": "2026-12-16 08:00"}]
        await practice_polling.read_changes(self.db, self.harbour.id)
        status = practice_polling.status(self.harbour)
        self.assertEqual(status["status"], PROBLEM)
        self.assertIn("has not reached Dentrix since 2026-12-16 08:00. Check that the server is on", status["message"])

    async def test_once_an_hour_a_linked_visit_the_system_no_longer_has_is_taken_as_deleted(self):
        patient = Patients(contact_id=encrypt_secret("contact-x"), contact_id_hash=hash_lookup("contact-x"),
                           Gender=encrypt_secret("Unknown"), phone=encrypt_secret(""), clinic_id=self.harbour.id,
                           pat_num=548955094)
        self.db.add(patient)
        await self.db.commit()
        day = (date.today() + timedelta(days=3)).isoformat()
        for apt_num in (1850853409, 1850854437):
            self.db.add(Appointments(clinic_id=self.harbour.id, pat_id=patient.id, AptNum=apt_num, event_id=f"ghl-{apt_num}",
                                     status="Scheduled", date=day, start_time=f"{day} 09:00:00",
                                     end_time=f"{day} 09:30:00", calendar_id="cal-hyg"))
        await self.db.commit()
        moved = {"id": 1850854437, "start_time": "2027-06-01T14:00:00.000Z"}
        self.nexhealth.alone = {1850854437: moved}  # moved past the window; 1850853409 is gone
        self.whole_read_due.return_value = True
        await practice_polling.read_changes(self.db, self.harbour.id)
        self.assertEqual(self.events(), [{"appointment": {"id": 1850853409, "deleted": True}, "timezone": "UTC"},
                                         {"appointment": moved, "timezone": "UTC"}])

    async def test_the_sweep_reads_only_connected_clinics_that_are_on_and_loaded(self):
        self.harbour.is_disabled = True
        await self.db.commit()
        self.assertEqual(await practice_polling.read_due(self.db), {"read": 0, "due": 0})
        self.harbour.is_disabled = False
        await self.db.commit()
        self.assertEqual(await practice_polling.read_due(self.db), {"read": 1, "due": 1})


if __name__ == "__main__":
    unittest.main()
