"""Dentrix, Eaglesoft and Dentrix Enterprise, reached through NexHealth: the adapter, its change
reader and its client translate the core's actions into NexHealth's API correctly.

The fake stands in for NexHealthApi and records exactly what the adapter sent. Clinic times are
New York's: 14:00 UTC on 2026-12-01 is 09:00 there.
"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from runtime_support import configure_test_environment
configure_test_environment()

import httpx

from app.domain.appointment_status import BROKEN, CANCELLED, COMPLETE, NO_SHOW, SCHEDULED
from app.domain.errors import CredentialsRejected, IncompleteAnswer, NotFound, ProviderUnavailable, RequestRefused
from app.domain.operations import RequestNotSent
from app.integrations.practice import registry
from app.integrations.practice.nexhealth import client as nexhealth_client
from app.integrations.practice.nexhealth.adapter import (
    DentrixPractice, NexHealthPractice, as_event, chair_dentists, read_visit,
)
from app.integrations.practice.nexhealth.client import NexHealthApi, NexHealthNotWrittenError, said, unwrap
from app.integrations.practice.nexhealth.events import NexHealthEvents, deleted_event
from app.integrations.practice.ports import NewAppointment, PracticeAppointment, PracticeSystem
from app.schemas.api import patient_model
from app.services.clinic_connections import CREDENTIAL_NAMES

NEW_YORK = ZoneInfo("America/New_York")
OP1, OP2, SALK, EINSTEIN = 328984, 328985, 544055328, 544055329


def row(appointment_id=1, *, start="2026-12-01T14:00:00.000Z", end="2026-12-01T14:30:00.000Z", **fields):
    """A NexHealth appointment row, as GET /appointments sends it."""
    base = {"id": appointment_id, "patient_id": 77, "operatory_id": OP1, "provider_id": SALK, "start_time": start,
            "end_time": end, "cancelled": False, "patient_missed": False, "unavailable": False, "checked_out": False,
            "deleted": False, "foreign_id": "abc", "created_at": "2026-11-20T15:00:00.000Z",
            "updated_at": "2026-11-21T15:00:00.000Z", "is_new_clients_patient": None}
    return {**base, **fields}


class FakeNexHealthClient:
    def __init__(self):
        self.location_id = 361482
        self.location = AsyncMock(return_value={"id": 361482})
        self.appointments = AsyncMock(return_value=[])
        self.appointment = AsyncMock(return_value=row())
        self.create_appointment = AsyncMock(return_value={"id": 900})
        self.update_appointment = AsyncMock(return_value={})
        self.patients = AsyncMock(return_value=[])
        self.patient = AsyncMock(return_value={})
        self.create_patient = AsyncMock(return_value={"id": 555})
        self.add_alert = AsyncMock(return_value={})


def adapter(client, *, dentists=None) -> DentrixPractice:
    return DentrixPractice(client, tz=NEW_YORK, dentists={OP1: SALK, OP2: EINSTEIN} if dentists is None else dentists)


class ReadingAppointmentsTests(unittest.TestCase):
    def test_times_are_read_on_the_clinics_wall_clock(self):
        visit = read_visit(row(), NEW_YORK)
        self.assertEqual((visit.start, visit.end), (datetime(2026, 12, 1, 9, 0), datetime(2026, 12, 1, 9, 30)))
        self.assertEqual(visit.entered_at, datetime(2026, 11, 20, 10, 0))

    def test_statuses_in_the_cores_words(self):
        self.assertEqual(read_visit(row(), NEW_YORK).status, SCHEDULED)
        cancelled = read_visit(row(cancelled=True), NEW_YORK)
        self.assertEqual((cancelled.status, cancelled.broken_kind), (BROKEN, CANCELLED))
        missed = read_visit(row(patient_missed=True), NEW_YORK)
        self.assertEqual((missed.status, missed.broken_kind), (BROKEN, NO_SHOW))
        self.assertEqual(read_visit(row(checked_out=True), NEW_YORK).status, COMPLETE)
        # Cancelled wins over checked out: it is off the schedule.
        self.assertEqual(read_visit(row(cancelled=True, checked_out=True), NEW_YORK).status, BROKEN)

    def test_a_block_of_time_is_no_visit(self):
        self.assertIsNone(read_visit(row(unavailable=True), NEW_YORK).status)

    def test_an_appointment_without_its_id_or_times_is_refused(self):
        from app.domain.errors import UnexpectedAnswer
        for broken in (row(id=None), row(start=None), row(end="soon"), row(patient_id="seven")):
            with self.subTest(broken=broken), self.assertRaises(UnexpectedAnswer):
                read_visit(broken, NEW_YORK)

    def test_not_written_yet_is_told(self):
        self.assertFalse(read_visit(row(foreign_id=None), NEW_YORK).written)
        self.assertTrue(read_visit(row(), NEW_YORK).written)


class NexHealthAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = FakeNexHealthClient()
        self.practice = adapter(self.client)

    def test_it_is_a_practice_system_named_for_its_dental_system(self):
        self.assertIsInstance(self.practice, PracticeSystem)
        self.assertEqual(self.practice.name, "Dentrix")
        self.assertFalse(self.practice.books_any_status)

    async def test_the_dentists_are_read_though_each_chair_books_with_one(self):
        # The chair -> dentist map once took the dentists() method's name: listing the dentists
        # for the settings page failed with "'dict' object is not callable" (review, 2026-12-16).
        self.client.providers = AsyncMock(return_value=[
            {"id": SALK, "name": "Jonas Salk"}, {"id": EINSTEIN, "display_name": "Albert Einstein"},
            {"id": 3, "name": "Gone", "inactive": True}])
        dentists = await self.practice.dentists()
        self.assertEqual([(d.provider_id, d.name) for d in dentists], [(EINSTEIN, "Albert Einstein"), (SALK, "Jonas Salk")])
        self.assertEqual(self.practice.chair_dentists, {OP1: SALK, OP2: EINSTEIN})

    async def test_a_chairs_day_holds_appointments_and_blocks_but_not_cancelled_ones(self):
        self.client.appointments.return_value = [
            row(1), row(2, unavailable=True), row(3, cancelled=True), row(4, patient_missed=True),
            row(5, operatory_id=OP2),  # another chair, should NexHealth ignore the filter
            row(6, deleted=True)]
        bookings = await self.practice.chair_bookings(OP1, date(2026, 12, 1))
        self.assertEqual([b.appointment_id for b in bookings], [1, 2])
        start, end = self.client.appointments.await_args.args
        self.assertEqual(start, datetime(2026, 12, 1, tzinfo=NEW_YORK))
        self.assertEqual(end, datetime(2026, 12, 2, tzinfo=NEW_YORK))
        self.assertEqual(self.client.appointments.await_args.kwargs["operatory"], OP1)

    async def test_a_chairs_day_that_cannot_be_read_in_full_is_refused(self):
        self.client.appointments.return_value = None
        with self.assertRaises(IncompleteAnswer):
            await self.practice.chair_bookings(OP1, date(2026, 12, 1))

    async def test_the_first_load_keeps_each_row_with_the_clinics_timezone(self):
        self.client.appointments.return_value = [row(1), row(2, cancelled=True)]
        events = await self.practice.scheduled_events(date(2026, 12, 1), date(2027, 1, 30))
        self.assertEqual(events, [{"appointment": row(1), "timezone": "America/New_York"},
                                  {"appointment": row(2, cancelled=True), "timezone": "America/New_York"}])
        start, end = self.client.appointments.await_args.args
        self.assertEqual((start.date(), end.date()), (date(2026, 12, 1), date(2027, 1, 31)))

    async def test_an_appointment_as_the_system_shows_it_now(self):
        now = await self.practice.appointment(1)
        self.assertEqual((now.chair, now.start, now.status, now.completed), (OP1, datetime(2026, 12, 1, 9), SCHEDULED,
                                                                             False))
        self.assertEqual(now.changed_at, datetime(2026, 11, 21, 10, 0))
        self.client.appointment.side_effect = NotFound("gone")
        self.assertIsNone(await self.practice.appointment(1))

    async def test_why_it_broke_is_said_by_nexhealth_itself(self):
        self.client.appointment.return_value = row(patient_missed=True)
        self.assertEqual(await self.practice.broken_kind(1, 77, broken_on=None), NO_SHOW)
        self.client.appointment.return_value = row(cancelled=True)
        self.assertEqual(await self.practice.broken_kind(1, 77, broken_on=None), CANCELLED)

    async def test_a_new_appointment_books_with_its_chairs_dentist_in_utc(self):
        start = datetime.now(NEW_YORK).replace(tzinfo=None, microsecond=0) + timedelta(days=2)
        appointment_id = await self.practice.create_appointment(NewAppointment(
            patient_id=77, chair=OP2, start=start, end=start + timedelta(minutes=30), status=SCHEDULED,
            note="x" * 200))
        self.assertEqual(appointment_id, 900)
        sent = self.client.create_appointment.await_args.args[0]
        self.assertEqual(sent["provider_id"], EINSTEIN)
        self.assertEqual(sent["operatory_id"], OP2)
        utc = start.replace(tzinfo=NEW_YORK).astimezone(timezone.utc)
        self.assertEqual(sent["start_time"], utc.strftime("%Y-%m-%dT%H:%M:%S+0000"))
        self.assertEqual(len(sent["note"]), 128)

    async def test_what_nexhealth_cannot_book_is_refused_before_sending_with_words_for_the_clinic(self):
        later = datetime.now(NEW_YORK).replace(tzinfo=None) + timedelta(days=2)
        cases = {"cancelled": NewAppointment(77, OP1, later, later + timedelta(minutes=30), BROKEN, None),
                 "started": NewAppointment(77, OP1, later - timedelta(days=4), later - timedelta(days=4, minutes=-30),
                                           SCHEDULED, None),
                 "no dentist": NewAppointment(77, 999, later, later + timedelta(minutes=30), SCHEDULED, None)}
        for case, appointment in cases.items():
            with self.subTest(case=case), self.assertRaises(RequestRefused) as refused:
                await self.practice.create_appointment(appointment)
            self.assertTrue(refused.exception.for_clinic)
        self.client.create_appointment.assert_not_awaited()

    async def test_a_move_sets_chair_and_time_and_broken_cancels(self):
        start = datetime(2026, 12, 3, 9, 0)
        await self.practice.move_appointment(1, chair=OP2, start=start, end=start + timedelta(minutes=45),
                                             status=SCHEDULED)
        sent = self.client.update_appointment.await_args.args[1]
        self.assertEqual(sent, {"operatory_id": OP2, "start_time": "2026-12-03T14:00:00+0000",
                                "end_time": "2026-12-03T14:45:00+0000"})  # no note: NexHealth's is left alone
        await self.practice.move_appointment(1, chair=OP2, start=start, end=start + timedelta(minutes=45), status=BROKEN,
                                             note="moved")
        sent = self.client.update_appointment.await_args.args[1]
        self.assertTrue(sent["cancelled"])
        self.assertEqual(sent["note"], "moved")

    async def test_a_new_patient_needs_email_birth_date_and_phone(self):
        with self.assertRaises(RequestRefused) as refused:
            await self.practice.create_patient(patient_model(FName="Ann", LName="Cole", Birthdate="1990-01-01"))
        self.assertIn("email and phone number", refused.exception.for_clinic)
        self.client.create_patient.assert_not_awaited()
        patient_id = await self.practice.create_patient(patient_model(
            FName="Ann", LName="Cole", Birthdate="1990-01-01", WirelessPhone="2125550101", Email="ann@example.com",
            Gender="female"))
        self.assertEqual(patient_id, 555)
        body = self.client.create_patient.await_args.args[0]
        self.assertIn(body["provider"]["provider_id"], (SALK, EINSTEIN))
        self.assertEqual(body["patient"]["bio"], {"date_of_birth": "1990-01-01", "phone_number": "2125550101",
                                                  "cell_phone_number": "2125550101", "gender": "Female"})

    async def test_patients_come_back_in_the_cores_words_and_inactive_ones_are_left_out(self):
        self.client.patients.return_value = [
            {"id": 1, "first_name": "Ann", "last_name": "Cole", "bio": {"date_of_birth": "1990-01-01"}},
            {"id": 2, "first_name": "Old", "last_name": "Cole", "inactive": True, "bio": {}}]
        found = await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01")
        self.assertEqual([(p.patient_id, p.first_name, p.birth_date) for p in found], [(1, "Ann", "1990-01-01")])
        self.client.patients.return_value = None
        with self.assertRaises(IncompleteAnswer):
            await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01")

    async def test_a_patients_details(self):
        self.client.patient.return_value = {"id": 9, "first_name": "Ann", "last_name": "Cole", "email": "a@x.com",
                                            "bio": {"date_of_birth": "1990-01-01", "phone_number": "1",
                                                    "cell_phone_number": "2"}}
        details = await self.practice.patient(9)
        self.assertEqual((details.mobile_phone, details.email, details.birth_date), ("2", "a@x.com", "1990-01-01"))
        self.client.patient.side_effect = NotFound("gone")
        self.assertIsNone(await self.practice.patient(9))

    async def test_popups_are_patient_alerts_and_comm_logs_are_not_written(self):
        await self.practice.add_popup(77, "Call back")
        self.client.add_alert.assert_awaited_once_with(77, "Call back")
        await self.practice.add_comm_log(77, "SMS sent")  # NexHealth has no communication log

    def test_each_chair_books_with_the_dentist_of_its_calendar(self):
        practice = SimpleNamespace(kind="practice", dentists={"cal-a": SALK, "cal-b": EINSTEIN})
        clinic = SimpleNamespace(
            operatory_calendar_map={"Broken": [{"calendar_id": "cal-b", "operatories": [OP1]}],
                                    "Scheduled": [{"calendar_id": "cal-a", "operatories": [OP1]},
                                                  {"calendar_id": "cal-b", "operatories": [OP2]},
                                                  {"calendar_id": "cal-c", "operatories": [3]}]},
            connection=lambda kind: practice)
        # OP1's Scheduled calendar wins over its Broken one; cal-c has no dentist yet.
        self.assertEqual(chair_dentists(clinic), {OP1: SALK, OP2: EINSTEIN})


class NexHealthEventsTests(unittest.TestCase):
    reader = NexHealthEvents("dentrix")

    def test_a_row_read_becomes_a_change_on_the_clinics_clock(self):
        change = self.reader.to_change(as_event(row(patient_missed=True, is_new_clients_patient=True), NEW_YORK))
        self.assertEqual((change.appointment_id, change.chair, change.start, change.status, change.new_patient),
                         (1, OP1, datetime(2026, 12, 1, 9, 0), BROKEN, True))
        self.assertIsNone(change.clinic_number)  # one location per clinic: always this clinic's

    def test_a_deleted_appointment_needs_only_its_id(self):
        change = self.reader.to_change(deleted_event(42, "America/New_York"))
        self.assertTrue(change.deleted)
        self.assertEqual(change.appointment_id, 42)

    def test_read_again_it_is_as_the_system_shows_it_now(self):
        saved = self.reader.to_change(as_event(row(), NEW_YORK))
        self.assertTrue(self.reader.as_change(saved, None).deleted)
        now = PracticeAppointment(appointment_id=1, patient_id=77, chair=OP2, start=datetime(2026, 12, 2, 9),
                                  end=datetime(2026, 12, 2, 10), status=SCHEDULED, completed=False, changed_at=None,
                                  read_at=None)
        self.assertEqual(self.reader.as_change(saved, now).chair, OP2)

    def test_nothing_is_taken_as_sent_by_it(self):
        self.assertFalse(self.reader.is_sender(headers={}, keys={"subdomain": "x", "location_id": "1"}))


class NexHealthClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clinic = SimpleNamespace(id=uuid.uuid4(), is_disabled=False)
        self.api = NexHealthApi(self.clinic, {"subdomain": "green", "location_id": "361482"}, system="Dentrix")

    def test_its_failures_name_the_dental_system_never_nexhealth(self):
        self.assertEqual(said({"error": ["NexHealth could not find it"]}, "Dentrix"), "Dentrix could not find it")
        with self.assertRaises(RequestRefused) as refused:
            unwrap({"code": False, "error": ["Nexhealth says no"]}, "Eaglesoft", "a read")
        self.assertNotIn("nexhealth", str(refused.exception).lower())

    def test_a_clinic_not_linked_yet_cannot_be_reached(self):
        for keys in ({}, {"subdomain": "green"}, {"subdomain": "green", "location_id": "abc"}):
            with self.subTest(keys=keys), self.assertRaises(CredentialsRejected):
                NexHealthApi(self.clinic, keys, system="Dentrix")

    async def test_lists_are_read_by_their_cursor_to_the_last_page(self):
        pages = [({"code": True, "data": [{"id": 1}, {"id": 2}], "page_info": {"has_next_page": True, "end_cursor": "c1"}}),
                 ({"code": True, "data": [{"id": 2}, {"id": 3}], "page_info": {"has_next_page": False}})]
        with patch.object(nexhealth_client, "_token", AsyncMock(return_value="t")), \
             patch.object(nexhealth_client, "call_provider", AsyncMock(side_effect=pages)) as call:
            rows = await self.api.every_page("/appointments", what="x", params={"start": "s"}, pages=5)
        self.assertEqual([r["id"] for r in rows], [1, 2, 3])  # 2 came twice: kept once
        second = call.await_args_list[1].kwargs["params"]
        self.assertEqual((second["end_cursor"], second["per_page"], second["subdomain"], second["location_id"]),
                         ("c1", 1000, "green", 361482))

    async def test_a_list_longer_than_its_pages_is_not_read_as_whole(self):
        page = {"code": True, "data": [{"id": 1}], "page_info": {"has_next_page": True, "end_cursor": "c"}}
        with patch.object(nexhealth_client, "_token", AsyncMock(return_value="t")), \
             patch.object(nexhealth_client, "call_provider", AsyncMock(side_effect=[page, {**page, "page_info": {
                 "has_next_page": True, "end_cursor": "d"}}])):
            self.assertIsNone(await self.api.every_page("/x", what="x", params={}, pages=2))

    async def test_a_refused_token_is_fetched_again_once(self):
        expired = nexhealth_client.NexHealthAuthError("expired")
        expired.__cause__ = _status_error(401, {})
        tokens = AsyncMock(side_effect=["old", "new"])
        with patch.object(nexhealth_client, "_token", tokens), \
             patch.object(nexhealth_client, "call_provider", AsyncMock(side_effect=[expired, {"code": True, "data": {"id": 361482}}])):
            self.assertEqual(await self.api.location(), {"id": 361482})
        self.assertEqual(tokens.await_args_list[1].kwargs, {"fresh": True})

    async def test_a_change_the_clinics_server_has_not_written_yet_is_tried_again_later(self):
        refused = nexhealth_client.NexHealthRequestError("400")
        refused.__cause__ = _status_error(400, {"code": False, "error": [
            "Cannot update appointment because it is not synced with the PMS and/or a live client"]})
        with patch.object(nexhealth_client, "_token", AsyncMock(return_value="t")), \
             patch.object(nexhealth_client, "call_provider", AsyncMock(side_effect=refused)):
            with self.assertRaises(NexHealthNotWrittenError) as raised:
                await self.api.update_appointment(1, {"cancelled": True})
        self.assertIsInstance(raised.exception, ProviderUnavailable)  # the line waits and tries again
        self.assertIsInstance(raised.exception, RequestNotSent)       # nothing was done


def _status_error(status: int, body: dict) -> httpx.HTTPStatusError:
    request = httpx.Request("PATCH", "https://nexhealth.info/appointments/1")
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, json=body, request=request))


class InstalledSystemsRegistryTests(unittest.TestCase):
    def test_the_three_systems_are_offered_with_their_own_names_and_keys(self):
        for provider, name in (("dentrix", "Dentrix"), ("eaglesoft", "Eaglesoft"),
                               ("dentrix_enterprise", "Dentrix Enterprise")):
            with self.subTest(provider=provider):
                self.assertTrue(issubclass(registry._SYSTEMS[provider], NexHealthPractice))
                self.assertEqual(registry.system_name(provider), name)
                self.assertEqual(CREDENTIAL_NAMES[provider], ("subdomain", "location_id"))
                self.assertIsNotNone(registry.practice_events_for(provider))
                self.assertFalse(registry.sends_changes(provider))  # FumiSync reads their changes


if __name__ == "__main__":
    unittest.main()
