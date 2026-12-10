"""Telling the dental system where to send its changes (owner, 2026-12-08).

OpenDental has no screen for a webhook URL: FumiSync makes its API subscriptions, with the
clinic's keys. The clinic only types the computer that sends the changes (the server running
OpenDental's API Service). Nothing is subscribed before the clinic's first load has finished;
from that moment on every change is sent, and never the appointments already there. FumiSync
keeps it so: the same name saved again asks again, new keys move the subscriptions, a removed
name or a switched-off clinic stops them, and the worker's sweep looks again every day.

A fake OpenDental that keeps subscriptions per customer key, as the real one does, and can be
down, refuse, or reject the keys.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update

from app.domain.errors import UnexpectedAnswer
from app.integrations.practice.opendental import client as od_client
from app.integrations.practice.opendental.adapter import POLLING_SECONDS, OpenDentalPractice
from app.integrations.practice.opendental.client import (
    OpenDentalAuthError, OpenDentalBusyError, OpenDentalRequestError, OpenDentalUnavailableError, openDentalApi,
)
from app.infrastructure import line_queue, pacer
from app.infrastructure.workers import appointments as worker
from app.integrations.practice.registry import practice_keys
from app.models.entities import ClinicIntegrations, PracticeSendingCleanup
from app.security.encryption import decode_json_secret
from app.schemas.api import dental_computer_in
from app.services import practice_changes, practice_cleanups, practice_sending
from app.services.clinic_time import zone
from app.services import dso_clinic_page_service as dso_pages
from app.services.dso_clinic_page_service import disable_dso_clinic
from app.services.errors import PermissionDenied
from test_clinic_settings import SettingsTestCase
from test_clinic_team import setUpModule, tearDownModule  # noqa: F401  (the module's guards)

URL = "https://fumisync.example/webhook/practice/opendental/clinic-1"
FMT = "%Y-%m-%d %H:%M:%S"  # OpenDental's times
_ROWS = object()


def now():
    return datetime.now(timezone.utc)


def utc(value):
    """SQLite gives times back without their zone; they were saved in UTC."""
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


class FakeSubscriptions:
    """One customer key's subscriptions in OpenDental, and the calls made about them."""

    def __init__(self):
        self.rows: list[dict] = []
        self.calls: list[tuple] = []
        self.trouble: Exception | None = None
        self.answer = _ROWS  # what GET answers: the rows, unless a test says otherwise
        self.while_asked = None  # something another request does while OpenDental is asked
        self.next_number = 100
        self.priorities = []  # the pace's priority each time the list is read

    def add(self, *, url=URL, table="Appointment", computer="FRONTSERVER", polling=POLLING_SECONDS, failures=0,
            reason="", start="2026-12-08 09:00:00", last_failure="0001-01-01 00:00:00"):
        self.rows.append({"SubscriptionNum": self.next_number, "EndPointUrl": url, "Workstation": computer,
                          "WatchTable": table, "PollingSeconds": polling, "UiEventType": "", "SubsequentFailures": failures,
                          "FailureReason": reason, "DateTimeStart": start, "DateTimeLastFailure": last_failure})
        self.next_number += 1

    def delivered(self, until: datetime, *, table=None):
        """OpenDental delivered every change made before until (its clock): it moves DateTimeStart on."""
        for row in self.rows:
            if table in (None, row["WatchTable"]):
                row.update(DateTimeStart=until.strftime(FMT), SubsequentFailures=0, FailureReason="")

    def failing(self, *, last_failure: datetime | None = None, reason="Unable to connect to the remote server"):
        """Every delivery fails (the last one at last_failure; now by default): DateTimeStart stays
        where the last one that worked left it."""
        last_failure = last_failure or datetime.now(timezone.utc).replace(tzinfo=None)
        for row in self.rows:
            row.update(SubsequentFailures=row["SubsequentFailures"] + 5, FailureReason=reason,
                       DateTimeLastFailure=last_failure.strftime(FMT))

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def tables(self, url):
        return sorted((row["WatchTable"], row["Workstation"]) for row in self.rows if row["EndPointUrl"] == url)

    def _check(self):
        if self.trouble is not None:
            raise self.trouble

    async def list_subscriptions(self):
        self.priorities.append(pacer.priority())
        self._check()
        self.calls.append(("GET",))
        listed = [dict(row) for row in self.rows] if self.answer is _ROWS else self.answer
        if self.while_asked is not None:  # the list is read; its answer is still on its way back
            await self.while_asked()
        return listed

    async def create_subscription(self, body):
        self._check()
        self.calls.append(("POST", body))
        # Without a DateTimeStart, OpenDental starts from now on its clock (the test clinics': UTC).
        start = body.get("DateTimeStart") or datetime.now(timezone.utc).strftime(FMT)
        self.add(url=body["EndPointUrl"], table=body["WatchTable"], computer=body["Workstation"],
                 polling=body["PollingSeconds"], start=start)
        return self.rows[-1]

    async def update_subscription(self, number, body):
        self._check()
        self.calls.append(("PUT", number, body))
        row = next(row for row in self.rows if row["SubscriptionNum"] == number)
        row.update({"Workstation": body.get("Workstation", row["Workstation"]),
                    "PollingSeconds": body.get("PollingSeconds", row["PollingSeconds"])})
        return row

    async def delete_subscription(self, number):
        self._check()
        self.calls.append(("DELETE", number))
        self.rows = [row for row in self.rows if row["SubscriptionNum"] != number]


# ------------------------------------------------------------------ OpenDental's subscriptions

class OpenDentalSubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.od = FakeSubscriptions()
        self.practice = OpenDentalPractice(self.od)

    async def test_a_new_clinic_gets_one_subscription_per_table_starting_now(self):
        state = await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual((state.connected, state.problem), (True, None))
        self.assertEqual(self.od.writes(), [
            ("POST", {"EndPointUrl": URL, "Workstation": "FRONTSERVER", "WatchTable": "Appointment", "PollingSeconds": 30}),
            ("POST", {"EndPointUrl": URL, "Workstation": "FRONTSERVER", "WatchTable": "AppointmentDeleted",
                      "PollingSeconds": 30}),
        ])  # no DateTimeStart: OpenDental starts now and never sends the appointments already there

    async def test_a_start_is_sent_on_opendentals_clock_format(self):
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER", start=datetime(2026, 12, 8, 9, 30))
        self.assertEqual([call[1].get("DateTimeStart") for call in self.od.writes()],
                         ["2026-12-08 09:30:00", "2026-12-08 09:30:00"])

    async def test_connecting_again_changes_nothing(self):
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.od.calls.clear()
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(self.od.calls, [("GET",)])

    async def test_a_new_computer_or_check_interval_is_put_on_the_same_subscriptions(self):
        self.od.add(computer="OLDPC")
        self.od.add(table="AppointmentDeleted", polling=5)
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(self.od.writes(), [("PUT", 100, {"Workstation": "FRONTSERVER", "PollingSeconds": 30}),
                                            ("PUT", 101, {"Workstation": "FRONTSERVER", "PollingSeconds": 30})])

    async def test_a_copy_is_removed_so_no_change_comes_twice(self):
        self.od.add()
        self.od.add()
        self.od.add(table="AppointmentDeleted")
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(self.od.writes(), [("DELETE", 101)])
        self.assertEqual(self.od.tables(URL), [("Appointment", "FRONTSERVER"), ("AppointmentDeleted", "FRONTSERVER")])

    async def test_anything_else_posting_to_our_url_is_removed(self):
        self.od.add(table="", polling=0)  # a screen event someone pointed at us
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertIn(("DELETE", 100), self.od.writes())
        self.assertEqual(self.od.tables(URL), [("Appointment", "FRONTSERVER"), ("AppointmentDeleted", "FRONTSERVER")])

    async def test_other_programs_and_other_clinics_sharing_the_database_are_left_alone(self):
        other_clinic = URL.replace("clinic-1", "clinic-2")
        self.od.add(url=other_clinic)
        self.od.add(url="https://reminders.example/hook", computer="RECEPTION")
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(await self.practice.disconnect_feed(url=URL), 2)
        self.assertEqual(self.od.tables(other_clinic), [("Appointment", "FRONTSERVER")])
        self.assertEqual(self.od.tables("https://reminders.example/hook"), [("Appointment", "RECEPTION")])
        self.assertEqual(self.od.tables(URL), [])

    async def test_a_trailing_slash_is_the_same_url(self):
        self.od.add(url=URL + "/")
        self.od.add(url=URL + "/", table="AppointmentDeleted")
        await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(self.od.writes(), [])

    async def test_failed_deliveries_are_reported_in_opendentals_words(self):
        self.od.add(failures=3, reason="The remote server returned an error: (503)")
        self.od.add(table="AppointmentDeleted", failures=1)
        state = await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(state.problem, "The remote server returned an error: (503); "
                                        "OpenDental could not deliver its last changes")
        self.od.rows[0].update(SubsequentFailures=0)
        self.od.rows[1].update(SubsequentFailures=0)
        self.assertIsNone((await self.practice.connect_feed(url=URL, computer="FRONTSERVER")).problem)

    async def test_how_far_it_delivered_is_the_earliest_of_its_subscriptions(self):
        self.od.add(start="2026-12-08 09:00:00")
        self.od.add(table="AppointmentDeleted", start="2026-12-07 18:30:00")
        state = await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(state.delivered_until, datetime(2026, 12, 7, 18, 30))  # on OpenDental's clock

    async def test_a_subscription_just_made_has_delivered_nothing(self):
        self.od.add()  # AppointmentDeleted's is missing: it is made now
        self.assertIsNone((await self.practice.connect_feed(url=URL, computer="FRONTSERVER")).delivered_until)
        self.assertIsNotNone((await self.practice.connect_feed(url=URL, computer="FRONTSERVER")).delivered_until)

    async def test_a_start_it_does_not_show_says_nothing(self):
        for start in ("0001-01-01 00:00:00", "", None, "soon"):
            self.od.rows.clear()
            self.od.add(start=start)
            self.od.add(table="AppointmentDeleted")
            with self.subTest(start=start):
                self.assertIsNone((await self.practice.connect_feed(url=URL, computer="FRONTSERVER")).delivered_until)

    async def test_failing_stays_at_the_last_delivery_and_past_three_days_says_what_is_lost(self):
        self.od.add(start="2026-12-01 09:00:00")
        self.od.add(table="AppointmentDeleted", start="2026-12-01 09:00:00")
        self.od.failing(last_failure=datetime(2026, 12, 3, 8, 0))  # two days: all of it comes once it can
        state = await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual((state.problem, state.delivered_until),
                         ("Unable to connect to the remote server", datetime(2026, 12, 1, 9)))
        self.od.failing(last_failure=datetime(2026, 12, 8, 8, 0))  # a week: what is past three days never comes
        state = await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(state.problem, "Unable to connect to the remote server. Nothing has been delivered since "
                                        "2026-12-01 09:00, and OpenDental re-sends only the last three days of "
                                        "changes once it can: appointments changed before 2026-12-05 08:00 must be "
                                        "checked by hand")
        self.assertEqual(state.delivered_until, datetime(2026, 12, 1, 9))

    async def test_an_answer_that_is_not_a_list_of_subscriptions_is_refused(self):
        for answer in (None, {"SubscriptionNum": 1}, [{"EndPointUrl": URL}], ["subscription"]):
            self.od.answer = answer
            with self.subTest(answer=answer), self.assertRaises(UnexpectedAnswer):
                await self.practice.connect_feed(url=URL, computer="FRONTSERVER")
        self.assertEqual(self.od.writes(), [])


class OpenDentalSubscriptionRequestTests(unittest.IsolatedAsyncioTestCase):
    def client(self, **clinic):
        details = {"id": uuid4(), "is_disabled": False, "clinic_number": 3, **clinic}
        return openDentalApi(SimpleNamespace(**details), {"developer_key": "dev", "customer_key": "cust"})

    async def test_subscriptions_carry_no_clinic_number_but_records_do(self):
        # A subscription belongs to the customer key: OpenDental's examples send no ClinicNum.
        sent = AsyncMock(return_value=[])
        with patch.object(od_client, "call_provider", sent):
            api = self.client()
            await api.list_subscriptions()
            await api.create_subscription({"WatchTable": "Appointment"})
            await api.update_subscription(14, {"Workstation": "PC"})
            await api.delete_subscription(14)
            await api.get_patient(7)
        calls = [(call.kwargs["method"], call.kwargs["url"].rsplit("/api/v1", 1)[1], call.kwargs.get("params"),
                  call.kwargs.get("json")) for call in sent.await_args_list]
        self.assertEqual(calls, [("GET", "/subscriptions", None, None),
                                 ("POST", "/subscriptions", None, {"WatchTable": "Appointment"}),
                                 ("PUT", "/subscriptions/14", None, {"Workstation": "PC"}),
                                 ("DELETE", "/subscriptions/14", None, None),
                                 ("GET", "/patients/7", {"clinicnum": 3}, None)])
        self.assertEqual(sent.await_args_list[0].kwargs["read_tries"], 2)  # someone may be waiting on the page

    def test_a_switched_off_clinic_is_refused_except_to_stop_its_changes(self):
        with self.assertRaises(OpenDentalAuthError):
            self.client(is_disabled=True)
        clinic = SimpleNamespace(id=uuid4(), is_disabled=True, clinic_number=0)
        self.assertIsInstance(openDentalApi(clinic, {"developer_key": "d", "customer_key": "c"}, allow_switched_off=True),
                              openDentalApi)


# ------------------------------------------------------------------ the clinic's settings page

class ChangesTestCase(SettingsTestCase):
    """Harbour's OpenDental: subscriptions kept per customer key (saved keys: "key"/"key")."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.od = defaultdict(FakeSubscriptions)
        self.feeds = []

        def feed_for(clinic, *, keys=None, allow_switched_off=False):
            if clinic.is_disabled and not allow_switched_off:
                raise OpenDentalAuthError("Clinic is disabled")  # as the real client
            customer = (keys or practice_keys(clinic))["customer_key"]
            if not customer:
                raise OpenDentalAuthError("OpenDental credentials are missing")  # as the real client
            self.feeds.append((customer, allow_switched_off))
            return OpenDentalPractice(self.od[customer])
        for found in (patch.object(practice_changes, "practice_feed_for", feed_for),
                      patch.object(practice_cleanups, "practice_feed_for", feed_for)):
            found.start()
            self.addCleanup(found.stop)
        self.url = practice_changes.changes_url(self.harbour)

    @property
    def practice(self):
        return self.harbour.connection("practice")

    async def save_computer(self, name, user=None, clinic=None):
        from app.controllers.workspaces import clinic_settings as routes
        return await routes.change_dental_computer((clinic or self.harbour).id, dental_computer_in(computer_name=name),
                                                   current_user=user or self.kemi, db=self.db)

    async def first_load_done(self, ago=timedelta(minutes=1)):
        # As first_load_finished notes it: changes are owed from that moment.
        self.practice.first_load_done_at = self.practice.changes_owed_from = now() - ago
        await self.db.commit()

    async def status(self, user=None):
        return (await self.page(user or self.kemi))["dental_system"]["changes"]

    async def stops_owed(self):
        """What old keys set up, still to be stopped with them (practice_cleanups)."""
        return list(await self.db.scalars(select(PracticeSendingCleanup).execution_options(populate_existing=True)))

    async def fresh(self):
        return await self.db.scalar(select(ClinicIntegrations).where(
            ClinicIntegrations.clinic_id == self.harbour.id, ClinicIntegrations.kind == "practice")
            .execution_options(populate_existing=True))

    async def answer_lost(self):
        """The computer is saved, and OpenDental makes the subscription, but its answer never comes
        back (a timeout): FumiSync does not mark it connected."""
        od = self.od["key"]
        make = od.create_subscription

        async def made_but_answer_lost(body):
            await make(body)
            raise OpenDentalUnavailableError("timed out")
        od.create_subscription = made_but_answer_lost
        await self.save_computer("FRONTSERVER")
        del od.create_subscription
        self.assertIsNone((await self.fresh()).changes_connected_at)
        self.assertEqual(od.tables(self.url), [("Appointment", "FRONTSERVER")])


class ComputerNameTests(ChangesTestCase):
    async def test_a_new_clinic_is_asked_for_the_computer(self):
        status = await self.status(self.sade)  # the whole team sees it
        self.assertEqual((status["computer_name"], status["status"]), (None, "no_computer"))
        self.assertIn("Type the name of the computer that sends OpenDental's changes", status["message"])

    async def test_the_name_is_kept_in_capitals_and_nothing_is_sent_before_the_first_load(self):
        answer = await self.save_computer(" frontserver ")
        self.assertFalse(answer["connected"])
        self.assertIn("once the clinic's first load is finished", answer["message"])
        self.assertEqual(self.practice.computer_name, "FRONTSERVER")
        self.assertEqual(self.feeds, [])  # OpenDental is not even asked
        self.assertEqual((await self.status())["status"], "waiting_for_first_load")
        self.assertEqual(await self.log(), [("kemi", "Set the computer that sends OpenDental's changes to FRONTSERVER",
                                             "success")])

    async def test_after_the_first_load_saving_the_name_connects_at_once(self):
        await self.first_load_done()
        answer = await self.save_computer("FRONTSERVER")
        self.assertTrue(answer["connected"])
        self.assertIn("now sends its appointment changes to FumiSync from FRONTSERVER", answer["message"])
        self.assertEqual(self.od["key"].tables(self.url), [("Appointment", "FRONTSERVER"),
                                                           ("AppointmentDeleted", "FRONTSERVER")])
        status = await self.status()
        self.assertEqual(status["status"], "connected")
        row = await self.fresh()
        self.assertIsNotNone(row.changes_connected_at)
        self.assertGreater(utc(row.changes_check_at), now() + timedelta(hours=23))  # looked at again tomorrow

    async def test_saving_the_same_name_again_asks_again(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        self.od["key"].rows.clear()  # someone deleted them in OpenDental
        answer = await self.save_computer("FRONTSERVER")
        self.assertTrue(answer["connected"])
        self.assertEqual(len(self.od["key"].tables(self.url)), 2)
        self.assertEqual(len(await self.log()), 1)  # the same name is not a change

    async def test_names_that_are_not_a_computer_are_refused(self):
        for name in ("All Workstations", "front/server", "x" * 64, "-front"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                dental_computer_in(computer_name=name)
        self.assertIsNone(dental_computer_in(computer_name="  ").computer_name)
        self.assertEqual(dental_computer_in(computer_name="od-server.02").computer_name, "OD-SERVER.02")

    async def test_a_new_name_moves_the_subscriptions(self):
        await self.first_load_done()
        await self.save_computer("OLDPC")
        await self.save_computer("FRONTSERVER")
        self.assertEqual(self.od["key"].tables(self.url), [("Appointment", "FRONTSERVER"),
                                                           ("AppointmentDeleted", "FRONTSERVER")])
        self.assertEqual([call[0] for call in self.od["key"].writes()], ["POST", "POST", "PUT", "PUT"])
        self.assertEqual((await self.log())[-1][1], "Changed the computer that sends OpenDental's changes from OLDPC "
                                                    "to FRONTSERVER")

    async def test_removing_the_name_stops_the_sending(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        answer = await self.save_computer(None)
        self.assertEqual(answer, {"connected": False, "message": "Removed. OpenDental does not send its changes to "
                                                                 "FumiSync."})
        self.assertEqual(self.od["key"].tables(self.url), [])
        row = await self.fresh()
        self.assertEqual((row.computer_name, row.changes_connected_at), (None, None))
        self.assertEqual((await self.log())[-1][1], "Removed the computer that sends OpenDental's changes (FRONTSERVER)")

    async def test_removing_the_name_stops_a_sending_whose_answer_was_lost(self):
        # Not marked connected, so removing the computer stopped nothing, and it kept sending.
        await self.first_load_done()
        await self.answer_lost()
        answer = await self.save_computer(None)
        self.assertEqual(answer["message"], "Removed. OpenDental does not send its changes to FumiSync.")
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(await self.stops_owed(), [])

    async def test_a_sending_whose_answer_was_lost_is_stopped_later_when_opendental_is_down(self):
        await self.first_load_done()
        await self.answer_lost()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        answer = await self.save_computer(None)
        self.assertIn("FumiSync stops them within the hour", answer["message"])
        self.od["key"].trouble = None
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=2))
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(await self.stops_owed(), [])

    async def test_a_computer_typed_again_before_the_stop_keeps_its_sending(self):
        await self.first_load_done()
        await self.answer_lost()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_computer(None)
        self.od["key"].trouble = None
        await self.save_computer("FRONTSERVER")  # back: the stop owed is no longer wanted
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=2))
        self.assertEqual(self.od["key"].tables(self.url), [("Appointment", "FRONTSERVER"),
                                                           ("AppointmentDeleted", "FRONTSERVER")])
        self.assertEqual(await self.stops_owed(), [])

    async def test_removing_the_name_before_the_first_load_asks_nothing(self):
        await self.save_computer("FRONTSERVER")
        await self.save_computer(None)
        self.assertEqual(self.feeds, [])
        self.assertEqual(await self.stops_owed(), [])

    async def test_staff_and_the_dso_owner_cannot_change_it(self):
        for user in (self.sade, self.tola):
            with self.subTest(user=user.full_name), self.assertRaises(HTTPException) as refused:
                await self.save_computer("FRONTSERVER", user=user)
            self.assertEqual(refused.exception.status_code, 403)
        self.assertIsNone(self.practice.computer_name)

    async def test_a_switched_off_clinic_cannot_change_it(self):
        self.harbour.is_disabled = True
        await self.db.commit()
        with self.assertRaises(PermissionDenied):
            await self.save_computer("FRONTSERVER")
        self.assertEqual(self.feeds, [])


class WhileOpenDentalIsAskedTests(ChangesTestCase):
    async def test_an_answer_about_a_computer_since_replaced_is_not_kept(self):
        await self.first_load_done()

        async def renamed_meanwhile():  # another manager, in another request
            await self.db.execute(update(ClinicIntegrations).where(
                ClinicIntegrations.clinic_id == self.harbour.id, ClinicIntegrations.kind == "practice")
                .values(computer_name="NEWPC").execution_options(synchronize_session=False))
            await self.db.commit()
        self.od["key"].while_asked = renamed_meanwhile
        await self.save_computer("OLDPC")
        row = await self.fresh()
        self.assertEqual((row.computer_name, row.changes_connected_at, row.changes_check_at), ("NEWPC", None, None))

    async def test_a_server_stop_right_after_saving_a_new_name_is_made_good_by_the_sweep(self):
        await self.first_load_done()
        await self.save_computer("OLDPC")  # connected: looked at again tomorrow

        async def server_stops(db, clinic_id):
            raise RuntimeError("the server stopped")
        with patch.object(practice_changes, "connect", server_stops), self.assertRaises(RuntimeError):
            await self.save_computer("NEWPC")
        self.assertEqual(await practice_changes.look_after_changes(self.db, now=now()), {"stopped": 0, "checked": 1})
        self.assertEqual(self.od["key"].tables(self.url), [("Appointment", "NEWPC"), ("AppointmentDeleted", "NEWPC")])

    async def test_a_second_caller_while_the_sending_is_set_up_makes_no_copy(self):
        # Codex review, 2026-12-09: OpenDental slow to answer, and the daily look (or a job tried
        # again after a timeout) meets a computer being saved. Both would read "nothing there
        # yet" and both make the subscriptions: every change read and sent twice.
        await self.first_load_done()
        meanwhile = []

        async def the_daily_look():
            self.od["key"].while_asked = None
            meanwhile.append(await practice_changes.connect(self.db, self.harbour.id))
        self.od["key"].while_asked = the_daily_look
        await self.save_computer("FRONTSERVER")
        self.assertEqual(meanwhile, [practice_changes.Outcome(None, busy=True)])  # asked again in minutes
        self.assertEqual(self.od["key"].tables(self.url), [("Appointment", "FRONTSERVER"),
                                                           ("AppointmentDeleted", "FRONTSERVER")])
        row = await self.fresh()
        self.assertIsNotNone(row.changes_connected_at)
        self.assertGreater(utc(row.changes_check_at), now() + timedelta(hours=23))  # the first caller's answer

    async def test_new_keys_saved_while_the_old_ones_set_up_are_set_up_by_the_next_sweep(self):
        # Codex review #2, 2026-12-09: kept, the old keys' answer marked the new keys connected for
        # a day while nothing sent with them, and what the old keys made was never stopped.
        await self.first_load_done()

        async def manager_saves_new_keys():
            self.od["key"].while_asked = None
            await self.save_dental_keys(customer="new-customer")  # its own setup is told "busy"
        self.od["key"].while_asked = manager_saves_new_keys
        await self.save_computer("FRONTSERVER")  # set up with the old keys, OpenDental slow
        row = await self.fresh()
        self.assertEqual((row.changes_connected_at, row.changes_check_at), (None, None))  # due at the next sweep
        self.assertEqual(len(await self.stops_owed()), 1)
        self.assertEqual(await practice_changes.look_after_changes(self.db, now=now() + timedelta(minutes=6)),
                         {"stopped": 1, "checked": 1})
        self.assertEqual((self.od["key"].tables(self.url), self.od["new-customer"].tables(self.url)), ([], SENDING))

    async def test_old_keys_setting_up_after_their_stop_ran_owe_it_again(self):
        # The old setup read its keys; new keys were saved, and their stop ran, before it asked
        # OpenDental. What it then makes is owed a stop again, from its own answer.
        await self.first_load_done()
        ask, saved = practice_changes.ask_to_send, []

        async def new_keys_first(db, feed, **asked):
            if not saved:  # the first ask only: the new keys' own setup asks through here too
                saved.append(True)
                await self.save_dental_keys(customer="new-customer")
            return await ask(db, feed, **asked)
        with patch.object(practice_changes, "ask_to_send", new_keys_first):
            await self.save_computer("FRONTSERVER")
        self.assertEqual(self.od["key"].tables(self.url), SENDING)  # made after its stop ran
        await practice_changes.look_after_changes(self.db, now=now())
        self.assertEqual((self.od["key"].tables(self.url), self.od["new-customer"].tables(self.url)), ([], SENDING))

    async def test_a_server_stopping_while_the_old_keys_set_up_still_owes_their_stop(self):
        await self.first_load_done()

        async def manager_saves_new_keys():
            self.od["key"].while_asked = None
            await self.save_dental_keys(customer="new-customer")
        self.od["key"].while_asked = manager_saves_new_keys

        async def server_stops(*args, **kwargs):
            raise RuntimeError("the server stopped")
        with patch.object(practice_changes, "_save", server_stops), self.assertRaises(RuntimeError):
            await self.save_computer("FRONTSERVER")  # the old keys' answer is never saved
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(minutes=6))
        self.assertEqual((self.od["key"].tables(self.url), self.od["new-customer"].tables(self.url)), ([], SENDING))

    async def test_one_clinics_sending_never_holds_up_anothers(self):
        await self.first_load_done()
        other = "https://fumisync.example/webhook/practice/opendental/clinic-2"
        meanwhile = []

        async def another_clinic_stops():
            self.od["key"].while_asked = None
            meanwhile.append(await practice_sending.stop_sending(self.db, OpenDentalPractice(self.od["other"]), url=other))
        self.od["key"].while_asked = another_clinic_stops
        await self.save_computer("FRONTSERVER")
        self.assertEqual(meanwhile, [0])  # asked, not "busy": the lock is the sending's, not everyone's

    async def test_a_sending_being_stopped_is_not_set_up_again_meanwhile(self):
        # The stop job of a switch-off, slow to answer; the clinic is switched back on and its
        # computer saved. Set up meanwhile, the stop would then remove what was just made.
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        meanwhile = []

        async def saved_again():
            self.od["key"].while_asked = None
            meanwhile.append(await practice_changes.connect(self.db, self.harbour.id))
        self.od["key"].while_asked = saved_again
        self.assertTrue(await practice_changes.disconnect(self.db, self.harbour.id))
        self.assertEqual(meanwhile, [practice_changes.Outcome(None, busy=True)])
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(await practice_changes.look_after_changes(self.db, now=now() + timedelta(minutes=6)),
                         {"stopped": 0, "checked": 1})  # the sweep sets it up again
        self.assertEqual(self.od["key"].tables(self.url), [("Appointment", "FRONTSERVER"),
                                                           ("AppointmentDeleted", "FRONTSERVER")])

    async def test_a_caller_that_failed_leaves_the_sending_free(self):
        await self.first_load_done()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_computer("FRONTSERVER")
        self.od["key"].trouble = None
        self.assertTrue((await practice_changes.connect(self.db, self.harbour.id)).connected)  # not "busy"
        self.assertEqual(len(self.od["key"].rows), 2)

    async def test_a_first_load_ending_as_the_clinic_is_switched_off_connects_nothing(self):
        await self.save_computer("FRONTSERVER")
        self.harbour.is_disabled = True
        await self.db.commit()
        self.assertIsNone(await practice_changes.first_load_finished(self.db, self.harbour.id))
        self.assertEqual(self.feeds, [])
        self.assertIsNone((await self.fresh()).changes_problem)


class DentalSystemTroubleTests(ChangesTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.first_load_done()

    async def test_an_unreachable_dental_system_is_asked_again_within_the_hour(self):
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        answer = await self.save_computer("FRONTSERVER")
        self.assertEqual(answer, {"connected": False, "message": "Saved, but OpenDental could not be reached. FumiSync "
                                                                 "tries again within the hour."})
        row = await self.fresh()
        self.assertEqual((row.computer_name, row.changes_connected_at, row.changes_problem), ("FRONTSERVER", None, None))
        self.assertLess(utc(row.changes_check_at), now() + timedelta(hours=1, minutes=1))
        self.assertEqual((await self.status())["status"], "connecting")

    async def test_a_busy_dental_system_is_asked_again_within_minutes(self):
        self.od["key"].trouble = OpenDentalBusyError("slow down", retry_after=30)
        answer = await self.save_computer("FRONTSERVER")
        self.assertEqual(answer, {"connected": False, "message": "Saved, but OpenDental is busy right now. FumiSync "
                                                                 "tries again within minutes."})
        row = await self.fresh()
        self.assertIsNone(row.changes_problem)  # no problem to show: it only waits its turn
        self.assertLess(utc(row.changes_check_at), now() + timedelta(minutes=6))
        self.assertEqual((await self.status())["status"], "connecting")

    async def test_a_refusal_is_shown_on_the_page(self):
        self.od["key"].trouble = OpenDentalRequestError("403 Forbidden")
        answer = await self.save_computer("FRONTSERVER")
        self.assertFalse(answer["connected"])
        status = await self.status()
        self.assertEqual(status["status"], "problem")
        self.assertEqual(status["message"], "OpenDental refused to send its changes to FumiSync. Check that FumiSync's "
                                            "key is enabled in OpenDental.")
        self.assertNotIn("403", status["message"])  # OpenDental's own words go to our logs, not the clinic

    async def test_rejected_keys_are_shown_on_the_page(self):
        self.od["key"].trouble = OpenDentalAuthError("401")
        await self.save_computer("FRONTSERVER")
        self.assertEqual((await self.status())["message"], "OpenDental refused the clinic's keys. Save them again on "
                                                           "this page.")

    async def test_failed_deliveries_reported_by_opendental_are_shown(self):
        await self.save_computer("FRONTSERVER")
        for row in self.od["key"].rows:
            row.update(SubsequentFailures=2, FailureReason="Unable to connect to the remote server")
        answer = await self.save_computer("FRONTSERVER")
        self.assertTrue(answer["connected"])
        self.assertEqual((await self.status())["message"], "OpenDental reports: Unable to connect to the remote server")
        self.assertLess(utc((await self.fresh()).changes_check_at), now() + timedelta(hours=1, minutes=1))

    async def test_a_problem_clears_once_it_is_solved(self):
        self.od["key"].trouble = OpenDentalRequestError("403")
        await self.save_computer("FRONTSERVER")
        self.od["key"].trouble = None
        await self.save_computer("FRONTSERVER")
        self.assertEqual((await self.status())["status"], "connected")


class FirstLoadTests(ChangesTestCase):
    async def test_the_end_of_the_first_load_connects_from_that_moment(self):
        await self.save_computer("FRONTSERVER")
        outcome = await practice_changes.first_load_finished(self.db, self.harbour.id)
        self.assertEqual(outcome, practice_changes.Outcome(True))
        done_at = (await self.fresh()).first_load_done_at
        self.assertIsNotNone(done_at)
        self.assertEqual(len(self.od["key"].tables(self.url)), 2)
        await practice_changes.first_load_finished(self.db, self.harbour.id)  # once is enough
        self.assertEqual((await self.fresh()).first_load_done_at, done_at)

    async def test_without_a_computer_the_end_of_the_first_load_is_only_noted(self):
        self.assertIsNone(await practice_changes.first_load_finished(self.db, self.harbour.id))
        self.assertIsNotNone((await self.fresh()).first_load_done_at)
        self.assertEqual(self.feeds, [])
        self.assertEqual((await self.status())["status"], "no_computer")


class OwedFromTests(ChangesTestCase):
    """What FumiSync sets up starts where the dental system owes its changes from, never from
    whenever setting it up finally worked (Codex review, 2026-12-08), an hour early."""

    def posted_starts(self, customer="key"):
        return [call[1].get("DateTimeStart") for call in self.od[customer].writes() if call[0] == "POST"]

    def on_clinic_clock(self, moment):
        moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        return ((moment - practice_changes.OWED_OVERLAP).astimezone(zone(self.harbour.clinic_timezone))
                .strftime("%Y-%m-%d %H:%M:%S"))

    async def test_the_first_connect_starts_where_the_first_load_ended(self):
        await self.save_computer("FRONTSERVER")  # before the first load: nothing is set up
        await practice_changes.first_load_finished(self.db, self.harbour.id)
        done_at = (await self.fresh()).first_load_done_at
        self.assertEqual(self.posted_starts(), [self.on_clinic_clock(done_at)] * 2)

    async def test_a_connect_that_failed_then_worked_still_starts_where_the_first_load_ended(self):
        await self.save_computer("FRONTSERVER")
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await practice_changes.first_load_finished(self.db, self.harbour.id)
        done_at = (await self.fresh()).first_load_done_at
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.od["key"].trouble = None
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=2))  # an hour later, it works
        self.assertEqual(self.posted_starts(), [self.on_clinic_clock(done_at)] * 2)  # nothing in between is lost
        self.assertEqual(len(self.od["key"].tables(self.url)), 2)

    def on_its_clock(self, ago=timedelta(0)):
        """A moment on OpenDental's clock (the test clinic's: UTC), as it writes them: whole seconds."""
        return (datetime.now(timezone.utc) - ago).replace(tzinfo=None, microsecond=0)

    async def owed_from(self):
        return utc((await self.fresh()).changes_owed_from)

    async def test_once_it_delivers_what_goes_missing_is_made_again_from_its_last_delivery(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        delivered = self.on_its_clock(timedelta(minutes=5))
        self.od["key"].delivered(delivered)
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=25))
        self.assertEqual(await self.owed_from(), utc(delivered))
        self.od["key"].rows.clear()  # deleted in OpenDental
        self.od["key"].calls.clear()
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=50))
        self.assertEqual(self.posted_starts(), [self.on_clinic_clock(delivered)] * 2)

    async def test_each_delivery_moves_the_start_on(self):
        await self.first_load_done(ago=timedelta(days=10))
        await self.save_computer("FRONTSERVER")
        delivered = self.on_its_clock()
        self.od["key"].delivered(delivered)
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=25))
        self.assertEqual(await self.owed_from(), utc(delivered))

    async def test_a_sending_that_keeps_failing_still_owes_everything_since_its_last_delivery(self):
        """Codex review, 2026-12-08: being set up is not having delivered."""
        await self.first_load_done(ago=timedelta(days=3))
        await self.save_computer("FRONTSERVER")
        delivered = self.on_its_clock(timedelta(days=2))
        self.od["key"].delivered(delivered)
        self.od["key"].failing()  # FumiSync could not be reached since: nothing more is delivered
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=25))
        self.assertIsNotNone((await self.fresh()).changes_connected_at)  # still set up...
        self.assertEqual(await self.owed_from(), utc(delivered))           # ...and still owing from there
        self.assertEqual((await self.status())["status"], "problem")
        self.od["key"].rows.clear()  # then the subscriptions are deleted in OpenDental
        self.od["key"].calls.clear()
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=26))
        self.assertEqual(self.posted_starts(), [self.on_clinic_clock(delivered)] * 2)  # nothing in between is lost

    async def test_the_table_delivered_least_decides_and_one_made_again_moves_nothing(self):
        await self.first_load_done(ago=timedelta(days=1))
        await self.save_computer("FRONTSERVER")
        moment = self.on_its_clock()
        self.od["key"].delivered(moment - timedelta(minutes=1), table="Appointment")
        self.od["key"].delivered(moment - timedelta(hours=3), table="AppointmentDeleted")
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=25))
        self.assertEqual(await self.owed_from(), utc(moment - timedelta(hours=3)))
        self.od["key"].rows = [row for row in self.od["key"].rows if row["WatchTable"] == "Appointment"]
        self.od["key"].delivered(moment, table="Appointment")
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=50))
        self.assertEqual(len(self.od["key"].tables(self.url)), 2)  # made again, from where changes are owed
        self.assertEqual(await self.owed_from(), utc(moment - timedelta(hours=3)))  # it has delivered nothing yet

    async def test_a_refused_check_keeps_the_start_where_it_was(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        practice = await self.fresh()
        practice.changes_owed_from = confirmed = now() - timedelta(days=2)
        await self.db.commit()
        self.od["key"].trouble = OpenDentalAuthError("401: the key was disabled")
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=25))
        self.assertEqual(utc((await self.fresh()).changes_owed_from), utc(confirmed))  # still owed from there

    async def test_what_already_sends_keeps_its_own_start(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        self.od["key"].calls.clear()
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=25))
        self.assertEqual(self.od["key"].writes(), [])  # nothing re-made, nothing put

    async def test_new_keys_start_from_the_last_delivery(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        delivered = self.on_its_clock(timedelta(minutes=5))
        self.od["key"].delivered(delivered)
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=25))
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(self.posted_starts("new-customer"), [self.on_clinic_clock(delivered)] * 2)

    async def test_switched_back_on_it_starts_then_not_before_the_switch_off(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        self.harbour.is_disabled = True
        await self.db.commit()
        self.assertTrue(await practice_changes.stop_switched_off(self.db, self.harbour.id))
        self.assertIsNone((await self.fresh()).changes_owed_from)
        self.harbour.is_disabled = False
        await self.db.commit()
        self.od["key"].calls.clear()
        await practice_changes.look_after_changes(self.db, now=now() + timedelta(minutes=1))
        self.assertEqual(self.posted_starts(), [None, None])  # from now: no DateTimeStart

    async def test_the_start_is_on_the_clinics_own_clock(self):
        self.harbour.clinic_timezone = "America/New_York"
        await self.db.commit()
        owed = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
        start = practice_changes.on_system_clock(self.harbour, owed)
        self.assertEqual(start, datetime(2026, 12, 8, 9, 0))  # 15:00 UTC is 10:00 there, an hour early
        self.assertIsNone(practice_changes.on_system_clock(self.harbour, None))
        self.assertEqual(practice_changes.from_system_clock(self.harbour, datetime(2026, 12, 8, 10, 0)),
                         owed)  # and back: its 10:00 is 15:00 UTC


class NewKeysTests(ChangesTestCase):
    async def test_new_keys_move_the_subscriptions_to_the_new_customer_key(self):
        # Subscriptions belong to the customer key: the old ones would keep posting with the old
        # key, which the webhook now refuses. Stopped with the old keys, made with the new.
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(self.od["new-customer"].tables(self.url), [("Appointment", "FRONTSERVER"),
                                                                    ("AppointmentDeleted", "FRONTSERVER")])
        self.assertEqual(self.feeds[-2:], [("key", True), ("new-customer", False)])  # a stop, with the old keys

    async def test_a_sending_made_but_never_confirmed_is_stopped_with_the_old_keys_too(self):
        # OpenDental made a subscription, but its answer never came back (a timeout): FumiSync
        # cannot know it is there, so it is stopped with the old keys all the same.
        await self.first_load_done()
        od = self.od["key"]
        make = od.create_subscription

        async def answer_lost(body):
            await make(body)
            raise OpenDentalUnavailableError("timed out")
        od.create_subscription = answer_lost
        await self.save_computer("FRONTSERVER")
        del od.create_subscription
        self.assertIsNone((await self.fresh()).changes_connected_at)  # it never heard back
        self.assertEqual(od.tables(self.url), [("Appointment", "FRONTSERVER")])
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(od.tables(self.url), [])

    async def test_good_keys_after_refused_ones_connect_at_once(self):
        # Codex review #2, 2026-12-09: refused keys leave it unconnected; good ones waited an hour.
        await self.first_load_done()
        self.od["key"].trouble = OpenDentalAuthError("401: the key was disabled")
        await self.save_computer("FRONTSERVER")
        self.assertIn("refused", (await self.fresh()).changes_problem)
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(self.od["new-customer"].tables(self.url), SENDING)
        row = await self.fresh()
        self.assertEqual((row.changes_problem, row.changes_connected_at is not None), (None, True))

    async def test_good_keys_after_refused_ones_are_due_at_the_next_sweep_should_nothing_run_after(self):
        await self.first_load_done()
        self.od["key"].trouble = OpenDentalAuthError("401: the key was disabled")
        await self.save_computer("FRONTSERVER")
        with patch.object(practice_changes, "after_new_keys", AsyncMock()):  # the server stopped there
            await self.save_dental_keys(customer="new-customer")
        self.assertEqual((await practice_changes.look_after_changes(self.db, now=now()))["checked"], 1)
        self.assertEqual(self.od["new-customer"].tables(self.url), SENDING)

    async def test_keys_that_could_not_be_read_are_replaced_at_the_next_sweep_should_nothing_run_after(self):
        await self.first_load_done()
        self.practice.credentials = {"developer_key": "unreadable", "customer_key": "unreadable"}
        await self.db.commit()
        await self.save_computer("FRONTSERVER")
        self.assertIn("keys are missing", (await self.fresh()).changes_problem)
        with patch.object(practice_changes, "after_new_keys", AsyncMock()):
            await self.save_dental_keys(customer="new-customer")
        self.assertEqual(await practice_changes.look_after_changes(self.db, now=now()), {"stopped": 0, "checked": 1})
        self.assertEqual(self.od["new-customer"].tables(self.url), SENDING)

    async def test_the_same_keys_saved_again_only_check(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        self.od["key"].calls.clear()
        await self.save_dental_keys(developer="key", customer="key")
        self.assertEqual(self.od["key"].calls, [("GET",)])

    async def test_a_clinic_not_connected_asks_nothing(self):
        await self.save_dental_keys()
        self.assertEqual(self.feeds, [])

    async def test_old_keys_the_dental_system_no_longer_takes_do_not_stop_the_new_ones(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        self.od["key"].trouble = OpenDentalAuthError("401: the old key was disabled")
        answer = await self.save_dental_keys(customer="new-customer")
        self.assertTrue(answer["checked"])
        self.assertEqual(len(self.od["new-customer"].tables(self.url)), 2)
        self.assertEqual(await self.stops_owed(), [])  # nothing can stop it: not tried again


SENDING = [("Appointment", "FRONTSERVER"), ("AppointmentDeleted", "FRONTSERVER")]


class OldKeysStopOwedTests(ChangesTestCase):
    """Codex review, 2026-12-09: only the old keys can stop what they set up. Kept (encrypted) with
    the new keys, they still stop it once OpenDental is back, or after a server stopped."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")  # sending, with the customer key "key"

    async def sweep(self, at):
        return await practice_changes.look_after_changes(self.db, now=at)

    async def test_new_keys_while_opendental_is_down_leave_the_old_sending_to_the_sweep(self):
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_dental_keys(customer="new-customer")
        self.assertEqual(self.od["new-customer"].tables(self.url), SENDING)  # the new keys send at once
        self.assertEqual(self.od["key"].tables(self.url), SENDING)  # refused by the webhook, still to stop
        [owed] = await self.stops_owed()
        self.assertEqual((owed.url, owed.attempts), (self.url, 1))
        self.assertGreater(utc(owed.next_try_at), now() + timedelta(minutes=50))  # in an hour
        self.assertEqual(await self.sweep(now()), {"stopped": 0, "checked": 0})  # not before then
        self.assertEqual((await self.stops_owed())[0].attempts, 1)  # not even tried
        self.od["key"].trouble = None
        self.assertEqual(await self.sweep(now() + timedelta(hours=2)), {"stopped": 1, "checked": 0})
        self.assertEqual((self.od["key"].tables(self.url), self.od["new-customer"].tables(self.url)), ([], SENDING))
        self.assertEqual(await self.stops_owed(), [])

    async def test_the_stop_owed_is_saved_with_the_keys_should_nothing_run_after(self):
        with patch.object(practice_changes, "after_new_keys", AsyncMock()):  # the server stopped there
            await self.save_dental_keys(customer="new-customer")
        self.assertEqual(len(await self.stops_owed()), 1)
        self.assertEqual(await self.sweep(now()), {"stopped": 1, "checked": 1})  # the next sweep does both
        self.assertEqual((self.od["key"].tables(self.url), self.od["new-customer"].tables(self.url)), ([], SENDING))

    async def test_a_busy_opendental_is_asked_again_in_minutes(self):
        self.od["key"].trouble = OpenDentalBusyError("slow down", retry_after=30)
        await self.save_dental_keys(customer="new-customer")
        [owed] = await self.stops_owed()
        self.assertLess(utc(owed.next_try_at), now() + timedelta(minutes=10))

    async def test_the_old_keys_are_kept_encrypted(self):
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_dental_keys(customer="new-customer")
        [owed] = await self.stops_owed()
        self.assertNotIn("customer_key", owed.keys)
        self.assertEqual(decode_json_secret(owed.keys), {"developer_key": "key", "customer_key": "key"})

    async def test_keys_changed_back_keep_the_sending_they_set_up(self):
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_dental_keys(customer="new-customer")
        self.od["key"].trouble = None
        await self.save_dental_keys(developer="key", customer="key")  # back to the first keys
        self.assertEqual([call for call in self.od["key"].writes() if call[0] == "DELETE"], [])  # never stopped
        self.assertEqual((self.od["key"].tables(self.url), self.od["new-customer"].tables(self.url)), (SENDING, []))
        self.assertEqual(await self.stops_owed(), [])

    async def test_a_stop_owed_for_two_weeks_is_given_up(self):
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_dental_keys(customer="new-customer")
        [owed] = await self.stops_owed()
        owed.created_at = now() - timedelta(days=15)
        await self.db.commit()
        self.od["key"].trouble = None
        self.od["key"].calls.clear()
        with self.assertLogs("app.services.practice_cleanups", "ERROR"):
            await self.sweep(now() + timedelta(hours=2))
        self.assertEqual(await self.stops_owed(), [])
        self.assertEqual(self.od["key"].calls, [])  # nothing more asked of keys that old

    async def test_a_switched_off_clinic_still_has_its_old_keys_sending_stopped(self):
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        await self.save_dental_keys(customer="new-customer")
        self.harbour.is_disabled = True
        await self.db.commit()
        self.od["key"].trouble = None
        await self.sweep(now() + timedelta(hours=2))
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(self.feeds[-1], ("key", True))  # a stop: the one call a switched-off clinic may make


class SweepTests(ChangesTestCase):
    async def connected(self):
        await self.first_load_done()
        await self.save_computer("FRONTSERVER")
        self.od["key"].calls.clear()
        self.od["key"].priorities.clear()

    async def sweep(self, at=None):
        return await practice_changes.look_after_changes(self.db, now=at or now())

    async def test_a_connected_clinic_is_looked_at_again_a_day_later(self):
        await self.connected()
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 0})  # not due yet
        self.od["key"].rows.clear()  # deleted in OpenDental meanwhile
        self.assertEqual(await self.sweep(now() + timedelta(hours=25)), {"stopped": 0, "checked": 1})
        self.assertEqual(len(self.od["key"].tables(self.url)), 2)

    async def switch_off(self):
        # The DSO switches Harbour off (its own page; nothing is asked of OpenDental there). The job
        # it queues is held here: run_stop_job runs it, as a worker would.
        self.stop_job = AsyncMock()
        with patch.object(dso_pages, "invalidate_dso_clinic_list_cache", AsyncMock()), \
                patch.object(line_queue, "ring_stop_practice_changes", self.stop_job), \
                patch.object(line_queue, "ring_account_emails", AsyncMock()):
            await disable_dso_clinic(self.db, dso_id=self.dso.id, clinic_id=self.harbour.id, disabled_by=self.tola.id)

    async def run_stop_job(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def session():
            yield self.db
        with patch.object(worker, "worker_session", session):
            return await worker.stop_practice_changes(self.harbour.id)

    async def test_switching_off_stops_the_sending_at_once(self):
        # Owner, 2026-12-08: blocked from that moment. The job runs within seconds, not at the sweep.
        await self.connected()
        await self.switch_off()
        self.stop_job.assert_awaited_once_with(self.harbour.id)
        self.assertEqual(await self.run_stop_job(), {"status": "stopped"})
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(self.feeds[-1], ("key", True))
        self.assertEqual(self.od["key"].priorities, [pacer.LIVE])  # urgent: before any bulk work
        self.assertIsNone((await self.fresh()).changes_connected_at)
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 0})  # nothing left for the sweep

    async def test_a_clinic_switched_on_again_before_the_job_runs_is_left_sending(self):
        await self.connected()
        await self.switch_off()
        self.harbour.is_disabled = False
        await self.db.commit()
        self.assertEqual(await self.run_stop_job(), {"status": "nothing to stop"})
        self.assertEqual(self.od["key"].calls, [])
        self.assertIsNotNone((await self.fresh()).changes_connected_at)

    async def test_a_clinic_that_never_sent_has_nothing_to_stop(self):
        await self.switch_off()
        self.assertEqual(await self.run_stop_job(), {"status": "nothing to stop"})
        self.assertEqual(self.feeds, [])

    async def test_a_stop_job_that_fails_is_made_good_by_the_sweep(self):
        await self.connected()
        await self.switch_off()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        with self.assertLogs(worker.logger, "WARNING"):
            self.assertEqual(await self.run_stop_job(), {"status": "not stopped"})
        self.od["key"].trouble = None
        self.assertEqual(await self.sweep(now() + timedelta(hours=1, minutes=1)), {"stopped": 1, "checked": 0})

    async def test_a_stop_turned_away_as_busy_is_tried_again_within_minutes(self):
        await self.connected()
        await self.switch_off()
        self.od["key"].trouble = OpenDentalBusyError("slow down", retry_after=30)
        await self.run_stop_job()
        self.assertLess(utc((await self.fresh()).changes_check_at), now() + timedelta(minutes=6))
        self.od["key"].trouble = None
        self.assertEqual(await self.sweep(now() + timedelta(minutes=6)), {"stopped": 1, "checked": 0})

    async def test_the_daily_look_is_bulk_work(self):
        # Nobody waits on it: a live change takes OpenDental's turns first.
        await self.connected()
        await self.sweep(now() + timedelta(hours=25))
        self.assertEqual(self.od["key"].priorities, [pacer.BULK])
        self.assertEqual(pacer.priority(), pacer.LIVE)

    async def test_a_switched_off_clinic_stops_sending_at_the_next_sweep(self):
        await self.connected()
        await self.switch_off()
        self.assertEqual(self.od["key"].calls, [])
        self.assertEqual(await self.sweep(), {"stopped": 1, "checked": 0})
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(self.feeds[-1], ("key", True))  # the one call a switched-off clinic may make
        self.assertIsNone((await self.fresh()).changes_connected_at)
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 0})

    async def test_switching_off_stops_a_sending_whose_answer_was_lost(self):
        # Codex review, 2026-12-09: not marked connected, so the switch-off stopped nothing, and it
        # kept sending. A stop is owed with the switch-off, and its job makes it.
        await self.first_load_done()
        await self.answer_lost()
        await self.switch_off()
        self.assertEqual(len(await self.stops_owed()), 1)
        self.assertEqual(await self.run_stop_job(), {"status": "stopped"})
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(self.feeds[-1], ("key", True))
        self.assertEqual(await self.stops_owed(), [])

    async def test_a_lost_switch_off_job_for_a_lost_answer_is_made_good_by_the_sweep(self):
        await self.first_load_done()
        await self.answer_lost()
        await self.switch_off()  # its job never runs
        await self.sweep()
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(await self.stops_owed(), [])

    async def test_a_switched_off_clinic_whose_stop_fails_is_stopped_within_the_hour(self):
        await self.first_load_done()
        await self.answer_lost()
        await self.switch_off()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        self.assertEqual(await self.run_stop_job(), {"status": "not stopped"})
        self.od["key"].trouble = None
        await self.sweep(now() + timedelta(hours=1, minutes=1))
        self.assertEqual(self.od["key"].tables(self.url), [])
        self.assertEqual(await self.stops_owed(), [])

    async def test_switching_off_before_the_first_load_owes_nothing(self):
        await self.save_computer("FRONTSERVER")  # first load not finished: nothing set up
        await self.switch_off()
        self.assertEqual(await self.stops_owed(), [])
        self.assertEqual(await self.run_stop_job(), {"status": "nothing to stop"})

    async def test_switching_off_with_no_computer_typed_owes_nothing(self):
        await self.first_load_done()  # nothing is set up without a computer
        await self.switch_off()
        self.assertEqual(await self.stops_owed(), [])

    async def test_a_connected_sending_is_stopped_once_not_owed_twice(self):
        await self.connected()
        await self.switch_off()
        self.assertEqual(await self.stops_owed(), [])  # disconnect stops it: no second stop
        self.assertEqual(await self.run_stop_job(), {"status": "stopped"})

    async def test_a_stop_that_fails_waits_an_hour(self):
        await self.connected()
        await self.switch_off()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 0})
        asked = len(self.feeds)
        await self.sweep(now() + timedelta(minutes=5))  # the next sweep does not ask again
        self.assertEqual(len(self.feeds), asked)
        self.od["key"].trouble = None
        self.assertEqual(await self.sweep(now() + timedelta(hours=1, minutes=1)), {"stopped": 1, "checked": 0})

    async def test_a_removed_name_whose_stop_failed_is_stopped_later(self):
        await self.connected()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        answer = await self.save_computer(None)
        self.assertIn("FumiSync stops them within the hour", answer["message"])
        self.od["key"].trouble = None
        self.assertEqual(await self.sweep(now() + timedelta(hours=1, minutes=1)), {"stopped": 1, "checked": 0})
        self.assertEqual(self.od["key"].tables(self.url), [])

    async def test_a_switched_off_clinic_without_keys_waits_an_hour_too(self):
        await self.connected()
        await self.switch_off()
        self.practice.credentials = {}
        await self.db.commit()
        built = len(self.feeds)
        self.assertEqual(await self.sweep(), {"stopped": 0, "checked": 0})
        self.assertGreater(utc((await self.fresh()).changes_check_at), now() + timedelta(minutes=59))
        await self.sweep(now() + timedelta(minutes=5))
        self.assertEqual(len(self.feeds), built)

    async def test_clinics_waiting_for_their_first_load_take_no_turn(self):
        # All clinics wait for their first load at first: they must not fill the sweep's turns
        # and keep a connected clinic from being looked at.
        await self.connected()
        lagoon = self.lagoon.connection("practice")
        lagoon.computer_name = "LAGOONPC"
        await self.db.commit()
        with patch.object(practice_changes, "SWEEP_LIMIT", 1):
            self.assertEqual(await self.sweep(now() + timedelta(hours=25)), {"stopped": 0, "checked": 1})
        self.assertEqual(self.od["key"].calls, [("GET",)])

    async def test_clinics_without_a_name_or_a_first_load_are_left_alone(self):
        await self.save_computer("FRONTSERVER")  # no first load yet
        self.assertEqual(await self.sweep(now() + timedelta(days=2)), {"stopped": 0, "checked": 0})
        self.assertEqual(self.feeds, [])



class SwitchBackOnTests(ChangesTestCase):
    """Switched back on within 30 days, the clinic goes on from where it stopped: OpenDental sends
    again every change since the switch-off (owner, 2026-12-09). Off longer, it starts again like a
    new clinic. The DSO's admins and managers may, as for switching it off."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.rung = {"resend": AsyncMock(), "first_load": AsyncMock(), "wake": AsyncMock()}
        for active in (patch.object(dso_pages, "invalidate_dso_clinic_list_cache", AsyncMock()),
                       patch.object(line_queue, "ring_stop_practice_changes", AsyncMock()),
                       patch.object(line_queue, "ring_account_emails", AsyncMock()),
                       patch.object(line_queue, "ring_resend_practice_changes", self.rung["resend"]),
                       patch.object(line_queue, "ring_first_load", self.rung["first_load"]),
                       patch.object(line_queue, "wake_clinic", self.rung["wake"])):
            active.start()
            self.addCleanup(active.stop)

    async def sending(self):
        await self.first_load_done(ago=timedelta(days=60))
        await self.save_computer("FRONTSERVER")

    async def switch_off(self, *, ago=timedelta(days=10)):
        """Switched off `ago` (moved back in time after the switch-off, as if it happened then)."""
        await disable_dso_clinic(self.db, dso_id=self.dso.id, clinic_id=self.harbour.id, disabled_by=self.tola.id)
        self.harbour.disabled_at = now() - ago
        await self.db.commit()
        return utc(self.harbour.disabled_at)

    async def worker(self, job, *args):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def session():
            yield self.db
        with patch.object(worker, "worker_session", session):
            return await job(*args)

    async def switch_on(self, by=None):
        return await dso_pages.enable_dso_clinic(self.db, dso_id=self.dso.id, clinic_id=self.harbour.id,
                                                 enabled_by=(by or self.tola).id)

    def on_clinic_clock(self, moment):
        return ((moment - practice_changes.OWED_OVERLAP).astimezone(zone(self.harbour.clinic_timezone))
                .strftime(FMT))

    def starts(self):
        return sorted({row["DateTimeStart"] for row in self.od["key"].rows if row["EndPointUrl"] == self.url})

    async def test_back_within_30_days_it_sends_again_every_change_since_the_switch_off(self):
        await self.sending()
        off = await self.switch_off()
        self.assertEqual(await self.worker(worker.stop_practice_changes, self.harbour.id), {"status": "stopped"})
        answer = await self.switch_on()
        self.assertEqual((answer.status, answer.sync), ("active", "catching_up"))
        self.rung["resend"].assert_awaited_once_with(self.harbour.id)
        self.rung["wake"].assert_awaited_once_with(self.harbour.id)  # the CRM changes that waited go on
        self.rung["first_load"].assert_not_awaited()
        self.assertEqual((await self.status())["status"], "connecting")
        self.assertEqual(await self.worker(worker.resend_practice_changes, self.harbour.id), {"status": "sending"})
        self.assertEqual(self.starts(), [self.on_clinic_clock(off)])  # an hour early, as every start
        practice = await self.fresh()
        self.assertIsNone(practice.changes_resend_from)
        self.assertEqual(utc(practice.changes_owed_from), off)
        self.assertEqual((await self.status())["status"], "connected")
        self.assertFalse((await self.fresh()).clinic.is_disabled)
        self.assertEqual(utc(self.harbour.disabled_at), off)  # kept: the line reads it (clinic_line)

    async def test_a_sending_never_stopped_is_made_again_from_the_switch_off(self):
        # OpenDental could not be reached when the clinic was switched off, so its sending went on
        # delivering: those changes were turned away, and OpenDental moved its start past them.
        await self.sending()
        off = await self.switch_off()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        with self.assertLogs(worker.logger, "WARNING"):
            await self.worker(worker.stop_practice_changes, self.harbour.id)
        self.od["key"].trouble = None
        self.od["key"].delivered(now().replace(tzinfo=None))
        old = {row["SubscriptionNum"] for row in self.od["key"].rows}
        await self.switch_on()
        self.od["key"].calls.clear()
        await self.worker(worker.resend_practice_changes, self.harbour.id)
        self.assertEqual({call[1] for call in self.od["key"].calls if call[0] == "DELETE"}, old)
        self.assertEqual(self.starts(), [self.on_clinic_clock(off)])
        self.assertEqual(len(self.od["key"].tables(self.url)), 2)

    async def test_while_it_cannot_be_stopped_nothing_new_is_set_up_and_the_sweep_tries_again(self):
        await self.sending()
        off = await self.switch_off()
        await self.switch_on()  # the stop job never ran: the old sending is still there
        od = self.od["key"]

        async def cannot_delete(number):
            raise OpenDentalUnavailableError("timed out")
        od.delete_subscription = cannot_delete  # its list would still be read, and a set-up still made
        self.assertEqual(await self.worker(worker.resend_practice_changes, self.harbour.id),
                         {"status": "tried again later"})
        self.assertEqual([call for call in od.calls if call[0] == "POST"][2:], [])  # only the first connect's
        self.assertEqual(utc((await self.fresh()).changes_resend_from), off)
        del od.delete_subscription
        self.od["key"].delivered(now().replace(tzinfo=None))
        self.assertEqual(await practice_changes.look_after_changes(self.db, now=now() + timedelta(hours=1, minutes=1)),
                         {"stopped": 0, "checked": 1})
        self.assertEqual(self.starts(), [self.on_clinic_clock(off)])
        self.assertIsNone((await self.fresh()).changes_resend_from)

    async def test_the_sweep_does_it_should_the_job_be_lost(self):
        await self.sending()
        off = await self.switch_off()
        await self.worker(worker.stop_practice_changes, self.harbour.id)
        await self.switch_on()  # its job never reaches a worker
        self.assertEqual(await practice_changes.look_after_changes(self.db), {"stopped": 0, "checked": 1})
        self.assertEqual(self.starts(), [self.on_clinic_clock(off)])

    async def test_the_sweep_does_it_when_neither_job_ever_ran(self):
        # The worker was down: the stop never happened, so the clinic is still marked connected,
        # with its next daily look a day away. Switched on, it is due at the very next sweep.
        await self.sending()
        off = await self.switch_off()
        await self.switch_on()
        self.assertIsNotNone((await self.fresh()).changes_connected_at)
        self.assertEqual((await self.status())["status"], "connecting")  # not yet sending again
        self.assertEqual(await practice_changes.look_after_changes(self.db), {"stopped": 0, "checked": 1})
        self.assertEqual(self.starts(), [self.on_clinic_clock(off)])

    async def test_after_a_failed_stop_the_next_sweep_does_it(self):
        # The stop could not reach OpenDental, so its next try was an hour away. Switched on (its
        # job lost), it does not wait for that hour.
        await self.sending()
        off = await self.switch_off()
        self.od["key"].trouble = OpenDentalUnavailableError("down")
        with self.assertLogs(worker.logger, "WARNING"):
            await self.worker(worker.stop_practice_changes, self.harbour.id)
        self.od["key"].trouble = None
        await self.switch_on()
        self.assertEqual(await practice_changes.look_after_changes(self.db), {"stopped": 0, "checked": 1})
        self.assertEqual(self.starts(), [self.on_clinic_clock(off)])

    async def test_switched_off_again_meanwhile_its_new_start_is_kept(self):
        await self.sending()
        await self.switch_off()
        await self.switch_on()
        clinic = await self.fresh()
        later = now() - timedelta(minutes=5)
        moved = practice_changes.Outcome(True)
        clinic.changes_resend_from = later  # switched off and on again while OpenDental was asked
        await self.db.commit()
        await practice_changes._save(self.db, self.harbour.id, computer="FRONTSERVER", keys=practice_keys(self.harbour),
                                     outcome=moved, resent_from=now() - timedelta(days=10))
        self.assertEqual(utc((await self.fresh()).changes_resend_from), later)

    async def test_off_just_under_30_days_still_goes_on_from_where_it_stopped(self):
        await self.sending()
        await self.switch_off(ago=timedelta(days=30) - timedelta(minutes=5))
        self.assertEqual((await self.switch_on()).sync, "catching_up")

    async def test_off_more_than_30_days_it_starts_again_like_a_new_clinic(self):
        from app.models.entities import ClinicFirstLoad
        await self.sending()
        await self.switch_off(ago=timedelta(days=30, minutes=5))
        await self.worker(worker.stop_practice_changes, self.harbour.id)
        answer = await self.switch_on()
        self.assertEqual(answer.sync, "starting_again")
        self.assertTrue(answer.message.startswith("It was off for more than 30 days, so it starts again like a new "
                                                  "clinic"), answer.message)
        self.rung["first_load"].assert_awaited_once_with(self.harbour.id)
        self.rung["resend"].assert_not_awaited()
        practice = await self.fresh()
        self.assertEqual((practice.first_load_done_at, practice.changes_owed_from, practice.changes_resend_from),
                         (None, None, None))
        load = await self.db.scalar(select(ClinicFirstLoad).where(ClinicFirstLoad.clinic_id == self.harbour.id))
        self.assertEqual((load.stage, load.read_at, load.queued), ("testing_keys", None, None))
        self.assertEqual((await self.status())["status"], "waiting_for_first_load")
        self.assertEqual(await practice_changes.look_after_changes(self.db), {"stopped": 0, "checked": 0})
        self.assertEqual(self.od["key"].tables(self.url), [])  # nothing until its first load is done

    async def test_started_again_a_sending_from_before_is_made_again_from_the_load(self):
        await self.sending()
        await self.switch_off(ago=timedelta(days=45))
        await self.switch_on()  # the stop never reached OpenDental: its sending is still there
        self.od["key"].delivered(now().replace(tzinfo=None))
        read_at = now() - timedelta(minutes=20)
        outcome = await practice_changes.first_load_finished(self.db, self.harbour.id, owed_from=read_at)
        self.assertEqual(outcome, practice_changes.Outcome(True))
        self.assertEqual(self.starts(), [self.on_clinic_clock(read_at)])
        self.assertIsNone((await self.fresh()).changes_resend_from)

    async def test_a_first_load_not_finished_when_switched_off_starts_again(self):
        answer_off = await self.switch_off(ago=timedelta(days=2))
        self.assertIsNotNone(answer_off)
        answer = await self.switch_on()
        self.assertEqual(answer.sync, "starting_again")
        self.assertTrue(answer.message.startswith("Its first load had not finished"), answer.message)


if __name__ == "__main__":
    unittest.main()
