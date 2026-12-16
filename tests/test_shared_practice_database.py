"""A DSO whose clinics share one OpenDental database (owner, 2026-12-08).

The DSO says so; FumiSync then makes ONE set of subscriptions for the database, from the one
computer the DSO typed, to the DSO's own address. Each change names its clinic (ClinicNum) and
goes to the DSO's clinic registered with that number, which syncs it to its own CRM. A change for
a clinic not registered, switched off, or whose first load is not finished is dropped; the
others never stop.

Each clinic keeps its own customer key (owner: it is always the clinic's own). The subscriptions
are made with one clinic's key (the sender), the first whose first load finished, and moved to
the next clinic's when it is switched off or its keys change. A DSO that does not share works
exactly as before: each clinic, its own subscriptions.

The fake OpenDental keeps subscriptions per customer key, as the real one does
(test_practice_changes.FakeSubscriptions).
"""
from datetime import datetime, timedelta, timezone
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from pydantic import ValidationError
from sqlalchemy import select

from app.controllers.workspaces import dso_dental_system as dso_routes
from app.domain.appointment_status import BROKEN, SCHEDULED
from app.infrastructure import line_queue
from app.infrastructure.workers import appointments as worker
from app.integrations.practice.opendental.client import OpenDentalUnavailableError
from app.models.entities import (
    Appointments, AppointmentSyncLog, Audit_logs, ClinicFirstLoad, DsoPracticeFeed, InboundEvent, OutboundEmail, Patients,
    PracticeSendingCleanup, QuarantinedRow,
    RegisteredClinics, RoleType, SyncAlert, UserNotification,
)
from app.schemas.api import cliniccreate, dso_dental_system_in, registerdso
from app.security.encryption import decode_json_secret, encrypt_secret, hash_lookup
from app.services import practice_changes, quarantine, registration, shared_practice_changes as shared
from app.services import dso_clinic_page_service as dso_pages
from app.services.dso_clinic_page_service import disable_dso_clinic
from app.services.errors import InvalidRequest, PermissionDenied
from clinic_rows import connections
from test_clinic_settings import MAP
from test_clinic_team import setUpModule, tearDownModule  # noqa: F401  (the module's guards)
from test_practice_changes import FMT, ChangesTestCase, now, utc

SENDING = [("Appointment", "ODSERVER"), ("AppointmentDeleted", "ODSERVER")]


def od_row(apt_num=700, *, clinic=1, chair=1, start="2026-12-20 09:00:00", **extra):
    """An appointment row as OpenDental's webhook sends it."""
    return {"AptNum": apt_num, "PatNum": 101, "Op": chair, "AptDateTime": start, "Pattern": "XXXXXX",
            "AptStatus": "Scheduled", "ClinicNum": clinic,
            "DateTStamp": datetime.now().strftime(FMT), **extra}


class SharedTestCase(ChangesTestCase):
    """Bright Smiles shares one OpenDental database, sent from ODSERVER. Harbour is its clinic 1
    (customer key "key"), Marina its clinic 2 ("marina-key", Ola its admin). Neither has finished
    its first load. Tola owns the DSO; Bisi manages it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        for active in (patch.object(shared, "practice_feed_for", practice_changes.practice_feed_for),
                       patch("app.services.appointment_sync_log_helper.publish_sync_log_changed", AsyncMock()),
                       patch.object(line_queue, "queue_clinic", AsyncMock())):
            active.start()
            self.addCleanup(active.stop)
        self.dso.shares_practice_database = True
        self.db.add(DsoPracticeFeed(dso_id=self.dso.id, provider="opendental", computer_name="ODSERVER"))
        self.marina = RegisteredClinics(
            id=uuid4(), crm_type="ghl", clinic_name="Marina", clinic_number=2, clinic_timezone="UTC",
            integrations=connections(customer_key="marina-key"), owner_id=self.tola.id, dso_id=self.dso.id,
            operatory_calendar_map=MAP)
        self.db.add(self.marina)
        await self.db.commit()
        self.ola = await self.user("ola")
        await self.role(self.ola, self.marina, RoleType.ADMIN)
        self.bisi = await self.user("bisi")
        await self.dso_role(self.bisi, RoleType.MANAGER)
        self.shared_url = shared.shared_changes_url(self.dso.id, "opendental")

    async def load_done(self, clinic):
        """Its first load finished, as the first load reports it."""
        return await practice_changes.first_load_finished(self.db, clinic.id)

    async def feed(self) -> DsoPracticeFeed:
        return await shared.feed_of(self.db, self.dso.id)

    async def stops_owed(self):
        return list(await self.db.scalars(select(PracticeSendingCleanup).execution_options(populate_existing=True)))

    def sending(self, key):
        return self.od[key].tables(self.shared_url)

    async def sweep(self, at=None):
        return await practice_changes.look_after_changes(self.db, now=at or now())

    async def switch_off(self, clinic):
        """The DSO switches the clinic off; the job it queues is held, and run_stop_job runs it."""
        self.stop_job = AsyncMock()
        with patch.object(dso_pages, "invalidate_dso_clinic_list_cache", AsyncMock()), \
                patch.object(line_queue, "ring_stop_practice_changes", self.stop_job), \
                patch.object(line_queue, "ring_account_emails", AsyncMock()):
            await disable_dso_clinic(self.db, dso_id=self.dso.id, clinic_id=clinic.id, disabled_by=self.tola.id)

    async def run_stop_job(self, clinic):
        @asynccontextmanager
        async def session():
            yield self.db
        with patch.object(worker, "worker_session", session):
            return await worker.stop_practice_changes(clinic.id)

    async def set_dental_system(self, user=None, **asked):
        return await dso_routes.change_dso_dental_system(self.dso.id, dso_dental_system_in(**asked),
                                                         current_user=user or self.tola, db=self.db)

    async def dental_system_page(self, user=None):
        return await dso_routes.get_dso_dental_system(self.dso.id, current_user=user or self.tola, db=self.db)


# ------------------------------------------------------------------ one sending for the database

class OneSendingTests(SharedTestCase):
    async def test_the_first_clinic_to_finish_its_first_load_sets_up_the_one_sending_with_its_key(self):
        outcome = await self.load_done(self.harbour)
        self.assertTrue(outcome.connected)
        self.assertEqual(self.sending("key"), SENDING)
        self.assertEqual(self.od["marina-key"].calls, [])  # one sending for the database, not one per clinic
        self.assertEqual(self.od["key"].tables(self.url), [])  # and none to Harbour's own address
        feed = await self.feed()
        self.assertEqual(feed.sender_clinic_id, self.harbour.id)
        self.assertIsNotNone(feed.changes_connected_at)
        # From that moment on, an hour early (the server's clock may differ): never what is already there.
        done = utc(self.practice.first_load_done_at)
        [start] = {call[1]["DateTimeStart"] for call in self.od["key"].writes() if call[0] == "POST"}
        self.assertEqual(start, (done - timedelta(hours=1)).strftime(FMT))

    async def test_a_clinic_finishing_later_joins_the_sending_already_there(self):
        await self.load_done(self.harbour)
        writes = list(self.od["key"].writes())
        await self.load_done(self.marina)
        self.assertEqual(self.od["key"].writes(), writes)  # nothing made again, nothing moved
        self.assertEqual(self.od["marina-key"].writes(), [])
        self.assertEqual((await self.feed()).sender_clinic_id, self.harbour.id)

    async def test_a_second_clinic_finishing_while_the_sending_is_set_up_makes_no_copy(self):
        # Codex review, 2026-12-09: both would read "nothing there yet" from a slow OpenDental,
        # and both make the database's subscriptions: every change sent twice.
        meanwhile = []

        async def marina_finishes():
            self.od["key"].while_asked = None
            meanwhile.append(await self.load_done(self.marina))
        self.od["key"].while_asked = marina_finishes
        self.assertTrue((await self.load_done(self.harbour)).connected)
        self.assertEqual(meanwhile, [practice_changes.Outcome(None, busy=True)])  # asked again in minutes
        self.assertEqual(self.sending("key"), SENDING)
        feed = await self.feed()
        self.assertEqual(feed.sender_clinic_id, self.harbour.id)
        self.assertGreater(utc(feed.changes_check_at), now() + timedelta(hours=23))  # the first caller's answer

    async def test_new_keys_for_the_sender_saved_while_it_is_set_up_are_set_up_by_the_next_sweep(self):
        # Codex review #2, 2026-12-09: kept, the old key's answer marked the sending connected for a
        # day while the webhook took only the new key: no clinic of the DSO synced.
        async def kemi_saves_new_keys():
            self.od["key"].while_asked = None
            await self.save_dental_keys(customer="new-customer")
        self.od["key"].while_asked = kemi_saves_new_keys
        await self.load_done(self.harbour)  # set up with Harbour's old key, OpenDental slow
        feed = await self.feed()
        self.assertEqual((feed.changes_connected_at, feed.changes_check_at), (None, None))  # due at the next sweep
        self.assertEqual(await self.sweep(now() + timedelta(minutes=6)), {"stopped": 1, "checked": 1})
        self.assertEqual((self.sending("key"), self.sending("new-customer")), ([], SENDING))

    async def test_the_senders_old_keys_setting_up_after_their_stop_ran_owe_it_again(self):
        ask, saved = shared.ask_to_send, []

        async def new_keys_first(db, feed, **asked):
            if not saved:  # the first ask only: the new keys' own setup asks through here too
                saved.append(True)
                await self.save_dental_keys(customer="new-customer")
            return await ask(db, feed, **asked)
        with patch.object(shared, "ask_to_send", new_keys_first):
            await self.load_done(self.harbour)
        self.assertEqual(self.sending("key"), SENDING)  # made after its stop ran
        await self.sweep()
        self.assertEqual((self.sending("key"), self.sending("new-customer")), ([], SENDING))

    async def test_keys_the_sending_lacked_set_it_up_at_the_next_sweep_should_nothing_run_after(self):
        self.practice.credentials = {"developer_key": "unreadable", "customer_key": "unreadable"}
        await self.db.commit()
        await self.load_done(self.harbour)
        self.assertIn("keys FumiSync can use", (await self.feed()).changes_problem)
        with patch.object(practice_changes, "after_new_keys", AsyncMock()):  # the server stopped there
            await self.save_dental_keys(customer="new-customer")
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 1})
        self.assertEqual(self.sending("new-customer"), SENDING)

    async def test_without_a_computer_yet_the_sending_stays_owed_from_the_first_clinics_first_load(self):
        # Harbour finished two hours ago, Marina now, and the computer is typed later: Harbour's
        # changes of those two hours are still owed, so the sending starts from Harbour's first load.
        feed = await self.feed()
        feed.computer_name = None
        await self.db.commit()
        await self.load_done(self.harbour)
        feed = await self.feed()
        feed.changes_owed_from = harbour_done = now() - timedelta(hours=2)
        await self.db.commit()
        await self.load_done(self.marina)
        await self.set_dental_system(shares_practice_database=True, computer_name="ODSERVER")
        [start] = {call[1]["DateTimeStart"] for call in self.od["key"].writes() if call[0] == "POST"}
        self.assertEqual(start, (harbour_done - timedelta(hours=1)).strftime(FMT))

    async def test_the_sending_is_owed_from_when_the_first_clinics_load_read_the_database(self):
        # Changes made while its appointments were being copied are sent too (services.first_load).
        feed = await self.feed()
        feed.computer_name = None
        await self.db.commit()
        read_at = now() - timedelta(minutes=40)
        await practice_changes.first_load_finished(self.db, self.harbour.id, owed_from=read_at)
        self.assertEqual(utc((await self.feed()).changes_owed_from), read_at)

    async def test_nothing_is_set_up_before_a_first_load_or_without_the_dsos_computer(self):
        feed = await self.feed()
        feed.computer_name = None
        await self.db.commit()
        self.assertIsNone(await self.load_done(self.harbour))
        self.assertEqual(self.od["key"].calls, [])
        # The owner types it: it connects at once, from where the first load ended.
        saved = await self.set_dental_system(shares_practice_database=True, computer_name="odserver")
        self.assertTrue(saved["connected"], saved["message"])
        self.assertEqual(self.sending("key"), SENDING)

    async def test_a_start_is_read_on_the_clock_furthest_behind(self):
        # Harbour in UTC, Marina in Los Angeles: FumiSync cannot know which one the database's server
        # keeps. Starting on Los Angeles' clock sends a few hours twice (dropped as nothing to do);
        # starting on UTC's could skip them.
        self.marina.clinic_timezone = "America/Los_Angeles"
        await self.db.commit()
        await self.load_done(self.harbour)
        done = utc(self.practice.first_load_done_at)
        [start] = {call[1]["DateTimeStart"] for call in self.od["key"].writes() if call[0] == "POST"}
        from zoneinfo import ZoneInfo
        expected = (done - timedelta(hours=1)).astimezone(ZoneInfo("America/Los_Angeles")).strftime(FMT)
        self.assertEqual(start, expected)

    async def test_the_clinics_page_shows_its_dsos_sending_and_takes_no_computer_of_its_own(self):
        await self.load_done(self.harbour)
        status = await self.status(self.sade)  # the whole team sees it
        self.assertEqual((status["status"], status["computer_name"], status["shared"]), ("connected", "ODSERVER", True))
        with self.assertRaises(InvalidRequest):
            await self.save_computer("FRONTDESK")
        self.assertIsNone(self.practice.computer_name)

    async def test_a_clinic_waiting_for_its_first_load_says_so(self):
        await self.load_done(self.harbour)
        status = await self.status(self.kemi)
        self.assertEqual(status["status"], "connected")
        marina = shared.clinic_changes_status(self.marina, await self.feed())
        self.assertEqual(marina["status"], "waiting_for_first_load")


# ------------------------------------------------------------------ moving the sending

class MovingTheSendingTests(SharedTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.load_done(self.harbour)
        await self.load_done(self.marina)

    async def test_switching_off_the_sender_moves_the_sending_to_the_next_clinics_key(self):
        owed = utc((await self.feed()).changes_owed_from)
        await self.switch_off(self.harbour)
        self.stop_job.assert_awaited_once_with(self.harbour.id)
        self.assertEqual(await self.run_stop_job(self.harbour), {"status": "stopped"})
        self.assertEqual(self.sending("key"), [])  # stopped first: never sent twice
        self.assertIn(("key", True), self.feeds)  # with the switched-off clinic's keys, only to stop
        self.assertEqual(self.sending("marina-key"), SENDING)
        [start] = {call[1]["DateTimeStart"] for call in self.od["marina-key"].writes() if call[0] == "POST"}
        self.assertEqual(start, (owed - timedelta(hours=1)).strftime(FMT))  # where it was owed from, not now
        self.assertEqual((await self.feed()).sender_clinic_id, self.marina.id)

    async def test_switching_off_another_clinic_moves_nothing(self):
        await self.switch_off(self.marina)
        self.assertEqual(await self.run_stop_job(self.marina), {"status": "nothing to stop"})
        self.assertEqual(self.sending("key"), SENDING)
        self.assertEqual(self.od["marina-key"].calls, [])

    async def test_switching_off_the_last_clinic_stops_the_sending(self):
        await self.switch_off(self.marina)
        await self.run_stop_job(self.marina)
        await self.switch_off(self.harbour)
        self.assertEqual(await self.run_stop_job(self.harbour), {"status": "stopped"})
        self.assertEqual((self.sending("key"), self.sending("marina-key")), ([], []))
        feed = await self.feed()
        self.assertEqual((feed.sender_clinic_id, feed.changes_connected_at, feed.changes_owed_from), (None, None, None))

    async def test_a_lost_switch_off_job_is_made_good_by_the_next_sweep(self):
        await self.switch_off(self.harbour)  # its job never runs
        self.assertIsNone((await self.feed()).changes_check_at)  # due at once, not in a day
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 1})
        self.assertEqual((self.sending("key"), self.sending("marina-key")), ([], SENDING))

    async def test_an_unreachable_opendental_keeps_the_old_sender_until_it_can_be_stopped(self):
        # Stopping the old key's subscriptions fails: making the new ones anyway would send
        # everything twice once OpenDental is back. The old key's deliveries are still taken meanwhile.
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.switch_off(self.harbour)
        self.assertEqual(await self.run_stop_job(self.harbour), {"status": "not stopped"})
        feed = await self.feed()
        self.assertEqual(feed.sender_clinic_id, self.harbour.id)
        self.assertEqual(self.od["marina-key"].calls, [])
        self.assertGreater(utc(feed.changes_check_at), now() + timedelta(minutes=50))  # in an hour
        self.od["key"].trouble = None
        self.assertEqual(await self.sweep(now() + timedelta(hours=2)), {"stopped": 0, "checked": 1})
        self.assertEqual((self.sending("key"), self.sending("marina-key")), ([], SENDING))

    async def test_new_keys_for_the_sender_move_its_sending_to_them(self):
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(self.sending("key"), [])  # stopped with the old key
        self.assertEqual(self.sending("new-customer"), SENDING)
        self.assertEqual((await self.feed()).sender_clinic_id, self.harbour.id)

    async def test_new_keys_for_the_sender_while_opendental_is_down_leave_the_old_sending_to_the_sweep(self):
        # Codex review, 2026-12-09: only the old key can stop what it set up; kept with the new keys.
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(self.sending("new-customer"), SENDING)  # the webhook takes only the new key now
        self.assertEqual(self.sending("key"), SENDING)
        [owed] = await self.stops_owed()
        self.assertEqual((owed.url, owed.clinic_id), (self.shared_url, self.harbour.id))
        self.od["key"].trouble = None
        self.assertEqual(await self.sweep(now() + timedelta(hours=2)), {"stopped": 1, "checked": 0})
        self.assertEqual((self.sending("key"), self.sending("new-customer")), ([], SENDING))
        self.assertEqual(await self.stops_owed(), [])

    async def test_the_stop_owed_is_saved_with_the_senders_keys_should_nothing_run_after(self):
        with patch.object(practice_changes, "after_new_keys", AsyncMock()):  # the server stopped there
            await self.save_dental_keys(customer="new-customer")
        self.assertEqual(await self.sweep(), {"stopped": 1, "checked": 1})  # the next sweep does both
        self.assertEqual((self.sending("key"), self.sending("new-customer")), ([], SENDING))

    async def test_keys_changed_back_after_the_sending_moved_have_their_old_sending_stopped(self):
        # Harbour's first key is no longer the sender's once Marina sends: what it set up is stopped.
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_dental_keys(customer="new-customer")
        feed = await self.feed()
        feed.sender_clinic_id = self.marina.id  # moved meanwhile (Harbour switched off and on again)
        await self.db.commit()
        self.od["key"].trouble = None
        await self.save_dental_keys(developer="key", customer="key")
        self.assertEqual(self.sending("key"), [])

    async def test_new_keys_for_another_clinic_move_nothing(self):
        writes = list(self.od["key"].writes())
        await self.save_dental_keys(self.ola, clinic=self.marina, customer="marina-new")
        self.assertEqual(self.od["key"].writes(), writes)
        self.assertEqual(self.od["marina-new"].writes(), [])

    async def test_what_opendental_says_it_delivered_is_read_on_the_clock_furthest_ahead(self):
        # 10:00 on the server's clock is 10:00 UTC in Harbour, 18:00 UTC in Los Angeles: owed from
        # the earlier, so a change made between the two is sent twice rather than never.
        self.marina.clinic_timezone = "America/Los_Angeles"
        await self.db.commit()
        self.od["key"].delivered(datetime(2026, 12, 8, 10, 0))
        await self.sweep(now() + timedelta(hours=25))
        self.assertEqual(utc((await self.feed()).changes_owed_from), datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc))

    async def test_the_sweep_looks_again_a_day_later(self):
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 0})  # not due yet
        self.od["key"].rows.clear()  # deleted in OpenDental meanwhile
        self.assertEqual(await self.sweep(now() + timedelta(hours=25)), {"stopped": 0, "checked": 1})
        self.assertEqual(self.sending("key"), SENDING)
        self.assertEqual(self.od["key"].tables(self.url), [])  # and Harbour gets none of its own

    async def test_the_sweep_stops_a_sending_the_dso_no_longer_wants(self):
        self.dso.shares_practice_database = False  # its stop failed when it was switched
        await self.db.commit()
        done = await self.sweep(now() + timedelta(hours=25))
        self.assertEqual(done["stopped"], 1)
        self.assertEqual(self.sending("key"), [])


class TellingTheDsoTests(SharedTestCase):
    """Owner, 2026-12-09: when the switched-off clinic's keys send the DSO's changes, the DSO's
    team is told where the sending goes, and the DSO's log says how it went once it is done."""

    MOVING = "Your clinics' OpenDental changes were sent with Harbour's keys. FumiSync is moving the sending to Marina's keys."
    MOVED = "Moved OpenDental's sending of your clinics' changes from Harbour's keys to Marina's"
    STOPPED = "Stopped OpenDental sending your clinics' changes: no clinic takes them now"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.load_done(self.harbour)
        await self.load_done(self.marina)

    async def told_dso(self, clinic):
        """What Bisi (the DSO's manager) reads in the bell, and what the owner's email says."""
        [notice] = await self.db.scalars(select(UserNotification).where(
            UserNotification.user_id == self.bisi.id, UserNotification.clinic_id == clinic.id))
        emails = [decode_json_secret(email.data) for email in await self.db.scalars(
            select(OutboundEmail).where(OutboundEmail.kind == "clinic_switched_off"))]
        [email] = [data for data in emails if data["clinic"] == clinic.clinic_name]
        return notice.message, email["sending"]

    async def dso_log(self, action):
        rows = await self.db.scalars(select(Audit_logs).where(Audit_logs.action == action)
                                     .execution_options(populate_existing=True))
        return [(row.actor_kind, row.summary, row.dso_id, row.clinic_id) for row in rows]

    async def test_switching_off_the_sender_tells_the_dso_where_the_sending_goes(self):
        await self.switch_off(self.harbour)
        notice, sending = await self.told_dso(self.harbour)
        self.assertEqual(notice, f"tola switched off Harbour. Its appointments have stopped syncing. {self.MOVING}")
        self.assertEqual(sending, self.MOVING)

    async def test_the_dsos_log_says_the_sending_moved_once_it_has_and_only_once(self):
        await self.switch_off(self.harbour)
        self.assertEqual(await self.dso_log("shared_sending_moved"), [])  # not before it happens
        await self.run_stop_job(self.harbour)
        self.assertEqual(await self.dso_log("shared_sending_moved"), [("fumisync", self.MOVED, self.dso.id, None)])
        await self.sweep(now() + timedelta(hours=25))
        await shared.connect(self.db, self.dso.id)
        self.assertEqual(len(await self.dso_log("shared_sending_moved")), 1)

    async def test_switching_off_another_clinic_says_nothing_about_the_sending(self):
        await self.switch_off(self.marina)
        notice, sending = await self.told_dso(self.marina)
        self.assertEqual((notice, sending), ("tola switched off Marina. Its appointments have stopped syncing.", None))
        await self.run_stop_job(self.marina)
        self.assertEqual(await self.dso_log("shared_sending_moved"), [])

    async def test_switching_off_the_last_clinic_says_the_sending_stops_and_logs_it(self):
        await self.switch_off(self.marina)
        await self.run_stop_job(self.marina)
        await self.switch_off(self.harbour)
        notice, sending = await self.told_dso(self.harbour)
        self.assertEqual(sending, "Your clinics' OpenDental changes were sent with Harbour's keys. No other clinic "
                                  "takes them, so FumiSync stops the sending.")
        self.assertTrue(notice.endswith(sending))
        await self.run_stop_job(self.harbour)
        self.assertEqual(await self.dso_log("shared_sending_stopped"), [("fumisync", self.STOPPED, self.dso.id, None)])

    async def test_a_lost_job_is_logged_by_the_sweep_that_moves_it(self):
        await self.switch_off(self.harbour)  # its job never runs
        await self.sweep()
        self.assertEqual(await self.dso_log("shared_sending_moved"), [("fumisync", self.MOVED, self.dso.id, None)])

    async def test_a_lost_job_for_the_last_clinic_is_logged_by_the_sweep_that_stops_it(self):
        await self.switch_off(self.marina)
        await self.run_stop_job(self.marina)
        await self.switch_off(self.harbour)  # its job never runs
        self.assertEqual((await self.sweep())["stopped"], 1)
        self.assertEqual(await self.dso_log("shared_sending_stopped"), [("fumisync", self.STOPPED, self.dso.id, None)])

    async def test_an_unreachable_opendental_logs_the_move_only_once_it_is_made(self):
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.switch_off(self.harbour)
        await self.run_stop_job(self.harbour)
        self.assertEqual(await self.dso_log("shared_sending_moved"), [])  # still on Harbour's keys
        self.od["key"].trouble = None
        await self.sweep(now() + timedelta(hours=2))
        self.assertEqual(await self.dso_log("shared_sending_moved"), [("fumisync", self.MOVED, self.dso.id, None)])

    async def test_no_other_clinic_with_keys_fumisync_can_use_says_the_sending_stays(self):
        practice = self.marina.connection("practice")
        practice.credentials = {**practice.credentials, "customer_key": "not-readable"}
        await self.db.commit()
        await self.switch_off(self.harbour)
        _, sending = await self.told_dso(self.harbour)
        self.assertEqual(sending, "Your clinics' OpenDental changes are sent with Harbour's keys, and no other clinic "
                                  "has OpenDental keys FumiSync can use, so the sending stays on them. Save keys on "
                                  "another clinic's settings page and FumiSync moves it.")

    async def test_stops_the_dso_asked_for_are_not_logged_as_no_clinic_left(self):
        self.dso.shares_practice_database = False
        await self.db.commit()
        self.assertEqual((await self.sweep(now() + timedelta(hours=25)))["stopped"], 1)
        await self.set_dental_system(shares_practice_database=True, computer_name=None)
        self.assertEqual(await self.dso_log("shared_sending_stopped"), [])

    async def test_a_dso_that_stopped_sharing_is_not_told_the_sending_moves(self):
        # Its sending is being stopped (the sweep does it), not moved: no clinic's keys take over.
        self.dso.shares_practice_database = False
        await self.db.commit()
        await self.switch_off(self.harbour)
        notice, sending = await self.told_dso(self.harbour)
        self.assertEqual((notice, sending), ("tola switched off Harbour. Its appointments have stopped syncing.", None))

    async def test_a_move_another_process_made_already_is_not_logged_again(self):
        await self.switch_off(self.harbour)
        await self.run_stop_job(self.harbour)
        await shared._new_sender(self.db, self.dso.id, self.marina, system="OpenDental")  # found moved under the lock
        self.assertEqual(len(await self.dso_log("shared_sending_moved")), 1)

    async def test_a_stop_another_process_made_already_is_not_logged_again(self):
        await self.switch_off(self.marina)
        await self.run_stop_job(self.marina)
        await self.switch_off(self.harbour)
        await self.run_stop_job(self.harbour)
        await shared.disconnect(self.db, self.dso.id, log=self.STOPPED)  # found stopped under the lock
        self.assertEqual(len(await self.dso_log("shared_sending_stopped")), 1)

    async def test_new_keys_for_the_sender_are_not_a_move(self):
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(await self.dso_log("shared_sending_moved"), [])


# ------------------------------------------------------------------ the webhook

class SharedWebhookTests(SharedTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.load_done(self.harbour)
        await self.load_done(self.marina)

    async def post(self, rows, *, key="key", emr="opendental", dso_id=None, path_end="", table="Appointment"):
        import httpx
        from main import app
        from app.infrastructure.database import get_db

        async def session():
            yield self.db

        app.dependency_overrides[get_db] = session
        self.addCleanup(app.dependency_overrides.clear)
        request = httpx.Request("POST", f"http://test/webhook/practice/{emr}/dso/{dso_id or self.dso.id}{path_end}",
                                json=rows, headers={"Authorization": key, "Event-Type": f"WatchTable: {table}"})
        with patch("app.infrastructure.middleware.async_redis", type("R", (), {"eval": AsyncMock(return_value=1)})()):
            response = await httpx.ASGITransport(app=app).handle_async_request(request)
            await response.aread()
            return response

    async def taken(self, clinic):
        return (await self.db.scalars(select(InboundEvent).where(
            InboundEvent.clinic_id == clinic.id, InboundEvent.origin == "practice"))).all()

    async def test_each_change_goes_to_the_clinic_its_number_names(self):
        response = await self.post([od_row(701, clinic=1), od_row(702, clinic=2), od_row(703, clinic=2)])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({k: response.json()[k] for k in ("received", "queued", "ignored")},
                         {"received": 3, "queued": 3, "ignored": 0})
        self.assertEqual(len(await self.taken(self.harbour)), 1)
        self.assertEqual(len(await self.taken(self.marina)), 2)
        self.assertIsNotNone((await self.feed()).last_change_at)

    async def test_a_clinic_not_registered_with_fumisync_is_dropped_and_the_others_still_sync(self):
        response = await self.post([od_row(701, clinic=3), od_row(702, clinic=1)])
        self.assertEqual((response.status_code, response.json()["queued"], response.json()["ignored"]), (200, 1, 1))
        self.assertEqual(len(await self.taken(self.harbour)), 1)

    async def test_a_clinic_whose_first_load_is_not_finished_is_dropped_until_it_is(self):
        coral = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Coral", clinic_number=3,
                                  clinic_timezone="UTC", integrations=connections(customer_key="coral-key"),
                                  owner_id=self.tola.id, dso_id=self.dso.id, operatory_calendar_map=MAP)
        self.db.add(coral)
        await self.db.commit()
        response = await self.post([od_row(701, clinic=3)])
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (0, 1))
        self.assertEqual(await self.taken(coral), [])
        await self.load_done(coral)  # three days later, say: the others never stopped
        self.assertEqual(self.od["coral-key"].calls, [])  # it joins the sending already there
        response = await self.post([od_row(701, clinic=3)])
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (1, 0))

    async def test_a_clinic_whose_first_load_is_under_way_takes_its_changes(self):
        # The DSO's sending already runs for its other clinics: it would never send these again.
        coral = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Coral", clinic_number=3,
                                  clinic_timezone="UTC", integrations=connections(customer_key="coral-key"),
                                  owner_id=self.tola.id, dso_id=self.dso.id, operatory_calendar_map=MAP)
        self.db.add(coral)
        start = ClinicFirstLoad(clinic_id=coral.id, stage="testing_keys")
        self.db.add(start)
        await self.db.commit()
        response = await self.post([od_row(701, clinic=3)])
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (0, 1))  # its keys not tested yet

        start.stage = "loading"
        await self.db.commit()
        response = await self.post([od_row(701, clinic=3)])
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (1, 0))
        [event] = await self.taken(coral)
        self.assertFalse(event.first_load)  # a live change: it goes before the first load's

        coral.is_disabled = True
        await self.db.commit()
        response = await self.post([od_row(702, clinic=3)])
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (0, 1))

    async def test_a_switched_off_clinic_is_dropped(self):
        self.marina.is_disabled = True
        await self.db.commit()
        response = await self.post([od_row(701, clinic=2), od_row(702, clinic=1)])
        self.assertEqual((response.status_code, response.json()["queued"], response.json()["ignored"]), (200, 1, 1))
        self.assertEqual(await self.taken(self.marina), [])

    async def test_a_row_that_names_no_clinic_it_can_read_is_held_as_the_dsos(self):
        # Partial batch on the shared database: the readable row goes to its clinic, the others are
        # held for our team as the DSO's (services.quarantine), never dropped.
        response = await self.post([od_row(701, clinic=1), "not a row", {"AptNum": 9, "ClinicNum": 2}])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({k: response.json()[k] for k in ("received", "queued", "ignored")},
                         {"received": 3, "queued": 1, "ignored": 0})
        self.assertNotIn("held", response.json())  # the public answer is unchanged
        rows = (await self.db.scalars(select(QuarantinedRow))).all()
        self.assertEqual(len(rows), 2)
        self.assertEqual({(row.dso_id, row.clinic_id, row.provider, row.source) for row in rows},
                         {(self.dso.id, None, "opendental", "changes")})
        alert = await self.db.scalar(select(SyncAlert).where(SyncAlert.code == quarantine.QUARANTINED))
        self.assertEqual((alert.audience, alert.clinic_id, alert.subject_key),
                         ("internal", (await self.feed()).sender_clinic_id, f"dso:{self.dso.id}"))
        row_id = rows[0].id
        self.assertEqual(await quarantine.replay(self.db, row_id, quarantine.Whose(self.harbour.id), by="Funmi"),
                         "not held")  # a clinic's command never reaches the DSO's rows
        self.assertEqual(await quarantine.replay(self.db, row_id, quarantine.Whose(dso_id=self.dso.id), by="Funmi"),
                         "still unreadable")

    async def test_a_held_row_of_the_shared_database_replayed_goes_to_the_clinic_it_names(self):
        from app.domain.errors import UnexpectedAnswer
        from app.integrations.practice.opendental.events import OpenDentalEvents
        real = OpenDentalEvents.to_change

        def refusing(reader, event):
            if event.get("row", {}).get("AptNum") == 702:
                raise UnexpectedAnswer("OpenDental sent an appointment without a readable AptDateTime")
            return real(reader, event)
        with patch.object(OpenDentalEvents, "to_change", refusing):
            response = await self.post([od_row(702, clinic=2)])
        self.assertEqual(response.json()["queued"], 0)
        [row] = (await self.db.scalars(select(QuarantinedRow))).all()
        row_id = row.id
        outcome = await quarantine.replay(self.db, row_id, quarantine.Whose(dso_id=self.dso.id), by="Funmi")
        self.assertEqual(outcome, "replaying")
        [event] = await self.taken(self.marina)
        self.assertIsNotNone(event.replayed_at)
        self.assertEqual(await self.taken(self.harbour), [])

    async def test_only_the_senders_key_is_taken(self):
        self.assertEqual((await self.post([od_row()], key="marina-key")).status_code, 403)
        self.assertEqual((await self.post([od_row()], key="wrong")).status_code, 403)
        self.assertEqual((await self.post([od_row()], key="")).status_code, 403)
        self.assertEqual((await self.post([od_row()])).status_code, 200)

    async def test_a_deletion_naming_no_clinic_goes_to_the_clinic_whose_logbook_holds_it(self):
        patient = Patients(contact_id=encrypt_secret("c"), contact_id_hash=hash_lookup("c"),
                           Gender=encrypt_secret("Unknown"), phone=encrypt_secret(""), clinic_id=self.marina.id,
                           pat_num=101)
        self.db.add(patient)
        await self.db.commit()
        self.db.add(Appointments(clinic_id=self.marina.id, pat_id=patient.id, AptNum=900, event_id="ghl-900",
                                 status=SCHEDULED, date="2026-12-20", start_time="2026-12-20 09:00:00",
                                 end_time="2026-12-20 09:30:00", calendar_id="calendar"))
        await self.db.commit()
        response = await self.post([{"AptNum": 900}, {"AptNum": 901}], table="AppointmentDeleted")
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (1, 1))
        self.assertEqual(len(await self.taken(self.marina)), 1)
        self.assertEqual(await self.taken(self.harbour), [])

    async def booked_at(self, clinic, apt_num=900, status=SCHEDULED, contact="c"):
        """The clinic's logbook holds the appointment, booked in its CRM."""
        patient = Patients(contact_id=encrypt_secret(contact), contact_id_hash=hash_lookup(contact),
                           Gender=encrypt_secret("Unknown"), phone=encrypt_secret(""), clinic_id=clinic.id,
                           pat_num=101)
        self.db.add(patient)
        await self.db.commit()
        self.db.add(Appointments(clinic_id=clinic.id, pat_id=patient.id, AptNum=apt_num,
                                 event_id=f"ghl-{clinic.clinic_number}-{apt_num}", status=status, date="2026-12-20",
                                 start_time="2026-12-20 09:00:00", end_time="2026-12-20 09:30:00",
                                 calendar_id="calendar"))
        await self.db.commit()

    async def test_an_appointment_moved_to_another_clinic_goes_to_both(self):
        # Codex review #4: Harbour's booking must be cancelled, as Marina books its own.
        await self.booked_at(self.harbour, 700)
        response = await self.post([od_row(700, clinic=2)])
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (2, 0))
        self.assertEqual(len(await self.taken(self.marina)), 1)
        [left] = await self.taken(self.harbour)
        log = await self.db.get(AppointmentSyncLog, left.sync_log_id)
        self.assertEqual(log.appointment_status, "Deleted")  # gone from Harbour's schedule

    async def test_one_already_cancelled_where_it_left_goes_only_where_it_is(self):
        await self.booked_at(self.harbour, 700, status=BROKEN)  # cancelled there by the move
        response = await self.post([od_row(700, clinic=2)])
        self.assertEqual(response.json()["queued"], 1)
        self.assertEqual(await self.taken(self.harbour), [])

    async def test_a_move_to_a_clinic_fumisync_does_not_sync_still_cancels_where_it_left(self):
        await self.booked_at(self.harbour, 700)
        response = await self.post([od_row(700, clinic=3)])  # clinic 3: not registered
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (1, 0))
        self.assertEqual(len(await self.taken(self.harbour)), 1)

    async def test_a_deletion_naming_no_clinic_after_a_move_goes_to_the_clinic_still_booked(self):
        await self.booked_at(self.harbour, 900, status=BROKEN, contact="c1")  # the clinic it left
        await self.booked_at(self.marina, 900, contact="c2")
        response = await self.post([{"AptNum": 900}], table="AppointmentDeleted")
        self.assertEqual(response.json()["queued"], 1)
        self.assertEqual((len(await self.taken(self.marina)), await self.taken(self.harbour)), (1, []))

    async def test_a_change_naming_no_clinic_after_a_move_goes_only_to_the_clinic_still_booked(self):
        await self.booked_at(self.harbour, 900, status=BROKEN, contact="c1")
        await self.booked_at(self.marina, 900, contact="c2")
        response = await self.post([od_row(900, clinic=0, start="2026-12-20 10:00:00")])  # 0: no clinic named
        self.assertEqual(response.json()["queued"], 1)
        self.assertEqual((len(await self.taken(self.marina)), await self.taken(self.harbour)), (1, []))

    async def test_a_deletion_naming_no_clinic_finds_a_booking_still_waiting_its_first_sync(self):
        # Codex review #5: deleted before the worker ran, the deletion was dropped and the booking synced.
        await self.post([od_row(905, clinic=2)])  # waiting in Marina's line, not linked yet
        response = await self.post([{"AptNum": 905}], table="AppointmentDeleted")
        self.assertEqual((response.json()["queued"], response.json()["ignored"]), (1, 0))
        self.assertEqual((len(await self.taken(self.marina)), await self.taken(self.harbour)), (2, []))

    async def test_a_deletion_naming_no_clinic_right_after_a_move_reaches_both_clinics(self):
        # Codex review #7: moved from Harbour to Marina, then deleted before either line ran. Only
        # Harbour got the deletion; Marina then booked a visit that no longer exists.
        await self.booked_at(self.harbour, 908)
        await self.post([od_row(908, clinic=2)])  # Harbour's booking to cancel, Marina's to make
        await self.post([{"AptNum": 908}], table="AppointmentDeleted")
        marinas = await self.taken(self.marina)
        self.assertEqual(len(marinas), 2)
        deletion = await self.db.get(AppointmentSyncLog, marinas[-1].sync_log_id)
        self.assertEqual(deletion.appointment_status, "Deleted")
        self.assertGreaterEqual(len(await self.taken(self.harbour)), 1)

    async def test_a_change_naming_no_clinic_after_a_move_still_goes_to_one_clinic(self):
        await self.booked_at(self.harbour, 909)
        await self.post([od_row(909, clinic=2)])
        response = await self.post([od_row(909, clinic=0, start="2026-12-20 10:00:00")])  # 0: no clinic named
        self.assertEqual(response.json()["queued"], 1)  # only a deletion goes to every clinic holding it

    async def test_a_move_while_the_first_sync_waits_goes_to_both(self):
        await self.post([od_row(906, clinic=1)])  # waiting in Harbour's line
        response = await self.post([od_row(906, clinic=2)])
        self.assertEqual(response.json()["queued"], 2)
        self.assertEqual((len(await self.taken(self.harbour)), len(await self.taken(self.marina))), (2, 1))

    async def test_a_booking_waiting_comes_before_one_cancelled_where_it_left(self):
        await self.booked_at(self.harbour, 907, status=BROKEN, contact="c1")  # moved away from Harbour
        await self.post([od_row(907, clinic=2)])  # its first sync in Marina waits
        response = await self.post([{"AptNum": 907}], table="AppointmentDeleted")
        self.assertEqual(response.json()["queued"], 1)
        self.assertEqual((len(await self.taken(self.marina)), await self.taken(self.harbour)), (2, []))

    async def test_a_word_added_to_the_address_reaches_the_same_webhook(self):
        response = await self.post([od_row()], path_end="/appointmentevent")
        self.assertEqual((response.status_code, response.json()["queued"]), (200, 1))

    async def test_a_wrong_address_is_refused(self):
        self.assertEqual((await self.post([od_row()], dso_id=uuid4())).status_code, 404)
        self.assertEqual((await self.post([od_row()], emr="dentrix")).status_code, 403)

    async def test_after_the_dso_stops_sharing_its_old_sending_is_answered_but_takes_nothing(self):
        self.dso.shares_practice_database = False
        await self.db.commit()
        response = await self.post([od_row()])
        self.assertEqual((response.status_code, response.json()["queued"], response.json()["ignored"]), (200, 0, 1))

    async def test_a_clinics_own_address_takes_nothing_while_its_dso_sends_for_it(self):
        # A sending of its own, left from before its DSO shared: the same changes come through the DSO.
        from app.integrations.practice.opendental.events import OpenDentalEvents
        from app.services.practice_webhook_service import accept_practice_changes
        reader = OpenDentalEvents()
        events = reader.read_events(headers={"Event-Type": "WatchTable: Appointment"}, body=[od_row()])
        result = await accept_practice_changes(self.db, self.harbour, events=events, reader=reader)
        self.assertEqual((result["received"], result["queued"]), (1, 0))


# ------------------------------------------------------------------ one pace per database

class PaceTests(SharedTestCase):
    """OpenDental runs every call on the office's own server: clinics sharing it share one pace,
    though each has its own customer key (Codex, 2026-12-09)."""

    async def pace_of(self, clinic):
        from app.integrations.practice.opendental.client import openDentalApi
        from app.integrations.practice.registry import practice_keys
        loaded = await self.db.get(RegisteredClinics, clinic.id, populate_existing=True)
        return openDentalApi(loaded, practice_keys(loaded)).pace.name

    async def test_clinics_sharing_a_database_share_one_pace_whatever_their_keys(self):
        self.assertEqual(await self.pace_of(self.harbour), await self.pace_of(self.marina))
        self.assertNotEqual(await self.pace_of(self.harbour), await self.pace_of(self.lagoon))  # its own database
        self.assertNotIn("marina-key", await self.pace_of(self.marina))

    async def test_a_dso_that_stops_sharing_gives_each_clinic_its_own_pace_again(self):
        self.dso.shares_practice_database = False
        await self.db.commit()
        self.assertNotEqual(await self.pace_of(self.harbour), await self.pace_of(self.marina))

    async def test_a_clinic_saved_since_it_was_read_keeps_its_pace_and_asks_the_database_nothing(self):
        # Forgotten at each save, the next read would be a query: async code cannot make one
        # from a plain attribute (MissingGreenlet).
        from app.integrations.practice.opendental.client import openDentalApi
        from app.integrations.practice.registry import practice_keys
        harbour = await self.db.get(RegisteredClinics, self.harbour.id, populate_existing=True)
        shared_pace = await self.pace_of(self.marina)
        harbour.clinic_name = "Harbour Dental"
        await self.db.commit()
        self.assertEqual(openDentalApi(harbour, practice_keys(harbour)).pace.name, shared_pace)

    async def test_a_clinic_just_made_gets_its_own_pace_without_asking_the_database(self):
        from app.integrations.practice.opendental.client import openDentalApi
        coral = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Coral", clinic_number=3,
                                  clinic_timezone="UTC", integrations=connections(customer_key="coral-key"),
                                  owner_id=self.tola.id, dso_id=self.dso.id, operatory_calendar_map=MAP)
        self.db.add(coral)
        await self.db.commit()
        pace = openDentalApi(coral, {"developer_key": "dev", "customer_key": "coral-key"}).pace.name
        self.assertNotEqual(pace, await self.pace_of(self.marina))  # its own, until it is read again


# ------------------------------------------------------------------ registration

class RegistrationTests(SharedTestCase):
    def clinic_form(self, **changes):
        form = dict(crm_type="ghl", emr_type="opendental", clinic_name="Coral", clinic_number=3,
                    clinic_timezone="UTC", od_developer_key="dev", od_customer_key="coral-key", crm_api_key="crm",
                    location_id="loc", calendar_id="cal", operatory_calendar_map=MAP)
        return cliniccreate(**{**form, **changes})

    def test_the_dso_form_asks_whether_its_clinics_share_one_database(self):
        form = registerdso(name="Coast Dental", shares_practice_database=True, emr_type="OpenDental",
                           computer_name="odserver")
        self.assertEqual((form.emr_type, form.computer_name), ("opendental", "ODSERVER"))
        self.assertIsNone(registerdso(name="Coast Dental", shares_practice_database=True,
                                      emr_type="opendental").computer_name)  # may be typed later
        for wrong in (dict(shares_practice_database=True), dict(emr_type="opendental"),
                      dict(computer_name="ODSERVER"),
                      dict(shares_practice_database=True, emr_type="opendental", computer_name="All Workstations")):
            with self.subTest(wrong), self.assertRaises(ValidationError):
                registerdso(name="Coast Dental", **wrong)
        self.assertFalse(registerdso(name="Coast Dental").shares_practice_database)  # as before

    async def test_a_sharing_dso_is_registered_with_its_one_sending(self):
        ade = await self.user("ade")
        dso = await registration.create_dso(self.db, user_id=ade.id, name="Coast Dental", shares_practice_database=True,
                                            emr_type="opendental", computer_name="ODSERVER")
        self.assertTrue(dso.shares_practice_database)
        feed = await shared.feed_of(self.db, dso.id)
        self.assertEqual((feed.provider, feed.computer_name, feed.changes_connected_at), ("opendental", "ODSERVER", None))
        with self.assertRaises(InvalidRequest):
            await registration.create_dso(self.db, user_id=(await self.user("yemi")).id, name="Other",
                                          shares_practice_database=True, emr_type="dentrix")

    async def test_a_dso_not_sharing_is_registered_as_before(self):
        dso = await registration.create_dso(self.db, user_id=(await self.user("ade")).id, name="Coast Dental")
        self.assertFalse(dso.shares_practice_database)
        self.assertIsNone(await shared.feed_of(self.db, dso.id))

    async def test_a_clinic_of_a_sharing_dso_is_on_its_system_with_its_number_and_no_computer(self):
        await registration._fits_shared_database(self.db, dso_id=self.dso.id, payload=self.clinic_form())
        # Dentrix takes no keys (it is installed on the clinic's server): a valid Dentrix form.
        for wrong in (dict(emr_type="dentrix", od_developer_key="", od_customer_key="", installer="clinic_it"),
                      dict(clinic_number=0),
                      dict(computer_name="FRONTDESK")):
            with self.subTest(wrong), self.assertRaises(InvalidRequest):
                await registration._fits_shared_database(self.db, dso_id=self.dso.id, payload=self.clinic_form(**wrong))

    async def test_a_clinic_not_sharing_may_type_its_computer_when_registering(self):
        self.dso.shares_practice_database = False
        await self.db.commit()
        form = self.clinic_form(computer_name="frontdesk")
        await registration._fits_shared_database(self.db, dso_id=self.dso.id, payload=form)
        clinic = registration._new_clinic(form, owner_id=self.tola.id, registered_by=self.tola.id, dso_id=self.dso.id)
        self.assertEqual(clinic.connection("practice").computer_name, "FRONTDESK")
        self.assertIsNone(registration._new_clinic(self.clinic_form(), owner_id=self.tola.id, registered_by=self.tola.id)
                          .connection("practice").computer_name)


# ------------------------------------------------------------------ the DSO's settings

class DsoSettingsTests(SharedTestCase):
    async def dso_log(self):
        rows = (await self.db.scalars(select(Audit_logs).where(Audit_logs.dso_id == self.dso.id, Audit_logs.shown.is_(True))
                                      .order_by(Audit_logs.created_at))).all()
        return [(row.actor_name, row.summary) for row in rows]

    async def test_the_whole_dso_team_sees_it_and_only_its_owner_changes_it(self):
        page = await self.dental_system_page(self.bisi)
        self.assertEqual((page["shares_practice_database"], page["emr_type"], page["can_edit"]), (True, "opendental", False))
        self.assertEqual(page["changes"]["status"], "waiting_for_first_load")
        self.assertTrue((await self.dental_system_page())["can_edit"])
        with self.assertRaises(PermissionDenied):
            await self.set_dental_system(self.bisi, shares_practice_database=False)
        self.assertTrue(await shared.shares(self.db, self.dso.id))

    async def test_removing_the_computer_stops_the_sending(self):
        await self.load_done(self.harbour)
        saved = await self.set_dental_system(shares_practice_database=True, computer_name=None)
        self.assertFalse(saved["connected"])
        self.assertEqual(self.sending("key"), [])
        self.assertEqual(await self.dso_log(), [("tola", "Removed the computer that sends OpenDental's changes (ODSERVER)")])

    async def test_a_new_computer_moves_the_sending(self):
        await self.load_done(self.harbour)
        await self.set_dental_system(shares_practice_database=True, computer_name="newserver")
        self.assertEqual(self.sending("key"), [("Appointment", "NEWSERVER"), ("AppointmentDeleted", "NEWSERVER")])

    async def test_switching_to_separate_databases_hands_each_clinic_what_was_owed(self):
        await self.load_done(self.harbour)
        # The shared sending has delivered further since Harbour's first load: that is where each
        # clinic's own sending must start, not back at the first load.
        delivered = now().replace(microsecond=0, tzinfo=None) - timedelta(minutes=20)
        self.od["key"].delivered(delivered)
        await self.sweep(now() + timedelta(hours=25))
        owed = utc((await self.feed()).changes_owed_from)
        self.assertEqual(owed, delivered.replace(tzinfo=timezone.utc))
        saved = await self.set_dental_system(shares_practice_database=False)
        self.assertFalse(saved["shares_practice_database"])
        self.assertEqual(self.sending("key"), [])
        harbour = await self.fresh()
        self.assertEqual((utc(harbour.changes_owed_from), harbour.changes_check_at), (owed, None))
        self.assertIsNone(self.marina.connection("practice").changes_owed_from)  # its first load is not finished
        # Each clinic types its own computer now; its own sending starts where the shared one had got to.
        await self.save_computer("FRONTDESK")
        [start] = {call[1]["DateTimeStart"] for call in self.od["key"].writes()
                   if call[0] == "POST" and call[1]["EndPointUrl"] == self.url}
        self.assertEqual(start, (owed - timedelta(hours=1)).strftime(FMT))
        self.assertEqual(await self.dso_log(), [("tola", "Set the DSO's clinics to each have their own OpenDental database")])

    async def test_switching_to_one_shared_database_stops_each_clinics_own_sending(self):
        await self.set_dental_system(shares_practice_database=False)
        await self.save_computer("FRONTDESK")
        await self.first_load_done(ago=timedelta(hours=3))
        await practice_changes.connect(self.db, self.harbour.id)
        self.assertEqual(len(self.od["key"].tables(self.url)), 2)
        owed = utc((await self.fresh()).changes_owed_from)
        saved = await self.set_dental_system(shares_practice_database=True, emr_type="opendental", computer_name="ODSERVER")
        self.assertTrue(saved["connected"], saved["message"])
        self.assertEqual(self.od["key"].tables(self.url), [])  # its own, stopped
        self.assertEqual(self.sending("key"), SENDING)  # the DSO's, from where Harbour's was owed from
        [start] = {call[1]["DateTimeStart"] for call in self.od["key"].writes()
                   if call[0] == "POST" and call[1]["EndPointUrl"] == self.shared_url}
        self.assertEqual(start, (owed - timedelta(hours=1)).strftime(FMT))
        # Its computer is still saved, but nothing makes it a sending of its own again.
        self.assertIsNone(await practice_changes.connect(self.db, self.harbour.id))
        await self.sweep(now() + timedelta(hours=25))
        self.assertEqual(self.od["key"].tables(self.url), [])

    async def test_switching_to_one_shared_database_stops_an_own_sending_whose_answer_was_lost(self):
        # Codex review, 2026-12-09: not marked connected, so the switch stopped nothing, and the
        # database sent each change twice: to the clinic's address and to the DSO's.
        await self.set_dental_system(shares_practice_database=False)
        await self.first_load_done(ago=timedelta(hours=3))
        await self.answer_lost()
        await self.set_dental_system(shares_practice_database=True, emr_type="opendental", computer_name="ODSERVER")
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(self.sending("key"), SENDING)
        self.assertEqual(await self.stops_owed(), [])

    async def test_an_own_sending_whose_answer_was_lost_is_stopped_later_when_opendental_was_down(self):
        await self.set_dental_system(shares_practice_database=False)
        await self.first_load_done(ago=timedelta(hours=3))
        await self.answer_lost()
        stop = self.od["key"].delete_subscription

        async def down(*args, **kwargs):
            raise OpenDentalUnavailableError("down")
        self.od["key"].delete_subscription = down
        await self.set_dental_system(shares_practice_database=True, emr_type="opendental", computer_name="ODSERVER")
        self.assertEqual(len(await self.stops_owed()), 1)
        self.od["key"].delete_subscription = stop
        await self.sweep(now() + timedelta(hours=2))
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(await self.stops_owed(), [])
        self.assertEqual(self.sending("key"), SENDING)  # the DSO's own, never stopped by it

    async def test_the_sweep_stops_a_clinics_own_sending_once_its_dso_sends_for_it(self):
        # Its stop failed when the DSO started sharing (OpenDental down): the sweep stops it later.
        await self.set_dental_system(shares_practice_database=False)
        await self.save_computer("FRONTDESK")
        await self.first_load_done()
        await practice_changes.connect(self.db, self.harbour.id)
        self.dso.shares_practice_database = True
        await self.db.commit()
        self.assertEqual((await self.sweep(now() + timedelta(hours=25)))["stopped"], 1)
        self.assertEqual(self.od["key"].tables(self.url), [])

    async def test_sharing_needs_every_clinic_on_the_system_with_its_number(self):
        await self.set_dental_system(shares_practice_database=False)
        self.marina.clinic_number = 0
        await self.db.commit()
        with self.assertRaises(InvalidRequest) as refused:
            await self.set_dental_system(shares_practice_database=True, emr_type="opendental")
        self.assertIn("Marina", str(refused.exception))
        self.marina.clinic_number = 2
        self.marina.connection("practice").provider = "dentrix"
        await self.db.commit()
        with self.assertRaises(InvalidRequest) as refused:
            await self.set_dental_system(shares_practice_database=True, emr_type="opendental")
        self.assertIn("Marina", str(refused.exception))
        self.assertFalse(await shared.shares(self.db, self.dso.id))

    async def test_a_dso_not_sharing_works_as_before(self):
        await self.set_dental_system(shares_practice_database=False)
        page = await self.dental_system_page()
        self.assertEqual((page["shares_practice_database"], page["changes"]), (False, None))
        await self.save_computer("FRONTDESK")
        await self.load_done(self.harbour)
        self.assertEqual(self.od["key"].tables(self.url), [("Appointment", "FRONTDESK"), ("AppointmentDeleted", "FRONTDESK")])
        self.assertEqual(self.sending("key"), [])


if __name__ == "__main__":
    unittest.main()
