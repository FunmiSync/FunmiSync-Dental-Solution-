"""A CRM change meets an appointment staff may have changed in the dental system since we wrote it.

The rule (booking_rules.against_the_system): the newest change wins, in whichever system it was
made, and a completed visit is never changed. To put the two changes in order, the dental
system's "last changed" time is placed on our clock (clinic_time.system_time_in_utc).
The whole path through the clinic line is in test_clinic_line.StaffChangeTests.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx

from runtime_support import configure_test_environment
configure_test_environment()

from app.domain.errors import NotFound, UnexpectedAnswer
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.client import (
    OpenDentalNotFoundError, OpenDentalRequestError, openDentalApi,
)
from app.integrations.practice.ports import PracticeAppointment
from app.security.encryption import encrypt_secret
from app.services.booking_rules import (
    ALREADY_THERE, CHANGED_THERE_LATER, CHANGED_THERE_UNCLEAR, COMPLETED, SEND, Slot, against_the_system,
)
from app.services.clinic_time import system_time_in_utc

NINE, TEN, ELEVEN = datetime(2026, 12, 1, 9), datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 11)
HALF_HOUR = timedelta(minutes=30)
LAST_SENT = Slot(NINE, NINE + HALF_HOUR, "Scheduled")  # what we wrote: 09:00
WANTED = Slot(TEN, TEN + HALF_HOUR, "Scheduled")        # the CRM moves it to 10:00
CRM_CHANGE = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)  # when that change reached us


def there(start=NINE, *, status="Scheduled", chair=1):
    """The appointment as the dental system shows it now."""
    return PracticeAppointment(appointment_id=12, patient_id=5, chair=chair, start=start, end=start + HALF_HOUR,
                               status=status, completed=status == "Complete", changed_at=None, read_at=None)


def decide(appointment, *, changed_at=None, chairs=None, crm_change=CRM_CHANGE):
    return against_the_system(appointment, wanted=WANTED, last_sent=LAST_SENT, chairs=chairs,
                              crm_changed_at=crm_change, there_changed_at=changed_at)


class NewestChangeWinsTests(unittest.TestCase):
    def test_a_change_the_system_already_shows_needs_nothing_sent_whoever_made_it(self):
        # Also how an echo ends: a change of ours that comes back finds itself already there.
        later = CRM_CHANGE + timedelta(hours=1)
        self.assertEqual(decide(there(TEN, chair=7), changed_at=later), ALREADY_THERE)  # any chair staff chose

    def test_moved_to_another_calendar_it_is_there_only_in_that_calendars_chairs(self):
        self.assertEqual(decide(there(TEN, chair=1), chairs=[1, 2]), ALREADY_THERE)
        earlier = CRM_CHANGE - timedelta(hours=1)
        self.assertEqual(decide(there(TEN, chair=7), chairs=[1, 2], changed_at=earlier), SEND)

    def test_untouched_since_we_wrote_it_the_crm_change_goes(self):
        for changed_at in (None, CRM_CHANGE + timedelta(hours=1)):  # a note or a chair changed: not time or status
            with self.subTest(changed_at=changed_at):
                self.assertEqual(decide(there(NINE, chair=2), changed_at=changed_at), SEND)

    def test_a_completed_visit_is_never_changed(self):
        for changed_at in (CRM_CHANGE - timedelta(days=1), CRM_CHANGE + timedelta(hours=1), None):
            with self.subTest(changed_at=changed_at):
                self.assertEqual(decide(there(NINE, status="Complete"), changed_at=changed_at), COMPLETED)

    def test_staff_changed_it_after_the_crm_change_arrived_theirs_stands(self):
        for staff in (there(ELEVEN), there(NINE, status="Broken")):
            with self.subTest(staff=staff):
                self.assertEqual(decide(staff, changed_at=CRM_CHANGE + timedelta(minutes=3)), CHANGED_THERE_LATER)

    def test_staff_changed_it_before_the_crm_change_arrived_the_crm_change_goes(self):
        self.assertEqual(decide(there(ELEVEN), changed_at=CRM_CHANGE - timedelta(minutes=3)), SEND)

    def test_changes_that_cannot_be_put_in_order_are_for_a_person(self):
        for changed_at in (CRM_CHANGE + timedelta(minutes=2), CRM_CHANGE - timedelta(minutes=2),
                           CRM_CHANGE + timedelta(seconds=30)):
            with self.subTest(changed_at=changed_at):
                self.assertEqual(decide(there(ELEVEN), changed_at=changed_at), CHANGED_THERE_UNCLEAR)
        self.assertEqual(decide(there(ELEVEN), changed_at=None), CHANGED_THERE_UNCLEAR)  # the system does not say
        self.assertEqual(decide(there(ELEVEN), changed_at=CRM_CHANGE, crm_change=None), CHANGED_THERE_UNCLEAR)


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


class DentalClockTests(unittest.TestCase):
    """OpenDental stamps DateTStamp on its own clock and does not document the timezone; it also
    sends serverDateTime, that clock as it answered."""

    def test_a_clock_on_the_clinics_local_time(self):
        # Lagos is UTC+1: 12:30 there is 11:30 UTC.
        self.assertEqual(system_time_in_utc(datetime(2026, 12, 1, 12, 30), datetime(2026, 12, 1, 13, 0),
                                            "Africa/Lagos", now=utc(2026, 12, 1, 12, 0)), utc(2026, 12, 1, 11, 30))

    def test_a_clock_kept_on_utc(self):
        self.assertEqual(system_time_in_utc(datetime(2026, 12, 1, 11, 30), datetime(2026, 12, 1, 12, 0),
                                            "Africa/Lagos", now=utc(2026, 12, 1, 12, 0)), utc(2026, 12, 1, 11, 30))

    def test_a_clock_running_a_little_fast_is_set_right(self):
        self.assertEqual(system_time_in_utc(datetime(2026, 12, 1, 12, 33), datetime(2026, 12, 1, 13, 3),
                                            "Africa/Lagos", now=utc(2026, 12, 1, 12, 0)), utc(2026, 12, 1, 11, 30))

    def test_a_daylight_saving_change_between_the_two_does_not_move_the_stamp(self):
        # Staff change it on Saturday at 10:20 (EDT, UTC-4); New York's clocks go back early on
        # Sunday; we read it on Monday at 10:00 (EST, UTC-5). The plain difference of the two
        # wall times would place the change an hour late: 15:20 UTC.
        self.assertEqual(system_time_in_utc(datetime(2026, 10, 31, 10, 20), datetime(2026, 11, 2, 10, 0),
                                            "America/New_York", now=utc(2026, 11, 2, 15, 0)), utc(2026, 10, 31, 14, 20))

    def test_what_cannot_be_told_is_none(self):
        now = utc(2026, 11, 2, 15, 0)
        cases = {
            "a clock neither local nor UTC": (datetime(2026, 11, 2, 7, 0), datetime(2026, 11, 2, 8, 0)),
            "a stamp the clock shows twice": (datetime(2026, 11, 1, 1, 30), datetime(2026, 11, 2, 10, 0)),
            "a stamp later than the clock": (datetime(2026, 11, 2, 10, 5), datetime(2026, 11, 2, 10, 0)),
            "no stamp": (None, datetime(2026, 11, 2, 10, 0)),
            "no clock": (datetime(2026, 11, 2, 9, 0), None),
        }
        for case, (stamp, clock) in cases.items():
            with self.subTest(case):
                self.assertIsNone(system_time_in_utc(stamp, clock, "America/New_York", now=now))


class OpenDentalAppointmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = SimpleNamespace(get_appointment=AsyncMock())
        self.practice = OpenDentalPractice(self.client)

    def row(self, **fields):
        return {"AptNum": 12, "PatNum": 5, "AptDateTime": "2026-12-01 09:00:00", "Pattern": "XXXXXX",
                "AptStatus": "Broken", "Op": 3, "DateTStamp": "2026-11-30 16:05:00",
                "serverDateTime": "2026-12-01 08:00:00", **fields}

    async def test_one_appointment_is_read_with_both_of_opendentals_clocks(self):
        self.client.get_appointment.return_value = self.row()
        self.assertEqual(await self.practice.appointment(12), PracticeAppointment(
            appointment_id=12, patient_id=5, chair=3, start=NINE, end=NINE + HALF_HOUR, status="Broken",
            completed=False, changed_at=datetime(2026, 11, 30, 16, 5), read_at=datetime(2026, 12, 1, 8, 0)))
        self.client.get_appointment.assert_awaited_once_with(Aptnum=12)

    async def test_complete_is_a_visit_that_took_place_and_op_0_is_no_chair(self):
        self.client.get_appointment.return_value = self.row(AptStatus="Complete", Op=0, DateTStamp="0001-01-01 00:00:00")
        appointment = await self.practice.appointment(12)
        self.assertEqual((appointment.completed, appointment.chair, appointment.changed_at), (True, None, None))

    async def test_an_appointment_deleted_in_opendental_reads_as_gone(self):
        self.client.get_appointment.side_effect = OpenDentalNotFoundError("OpenDental has no such record")
        self.assertIsNone(await self.practice.appointment(12))

    async def test_an_answer_that_cannot_be_read_is_refused(self):
        for answer in (None, [self.row()], self.row(AptNum=13), self.row(AptStatus=""), self.row(AptStatus=None)):
            with self.subTest(answer=answer), self.assertRaises(UnexpectedAnswer):
                self.client.get_appointment.return_value = answer
                await self.practice.appointment(12)

    async def test_only_a_404_means_not_found(self):
        api = openDentalApi(SimpleNamespace(id=uuid4(), is_disabled=False, clinic_number=1,
                                            od_developer_key=encrypt_secret("key"),
                                            od_customer_key=encrypt_secret("key")))
        for status, error in ((404, OpenDentalNotFoundError), (400, OpenDentalRequestError)):
            response = httpx.Response(status, request=httpx.Request("GET", "https://provider.invalid/appointments/12"))
            client = MagicMock(request=AsyncMock(return_value=response))
            with self.subTest(status=status), \
                 patch("app.infrastructure.http_client.shared_client", return_value=client), \
                 self.assertRaises(error) as raised:
                await api.get_appointment(12)
            # A 404 is still a refusal, so everything that handled one before still does.
            self.assertIsInstance(raised.exception, OpenDentalRequestError)
            self.assertEqual(isinstance(raised.exception, NotFound), status == 404)
            self.assertEqual(client.request.await_args.args, ("GET", "https://api.opendental.com/api/v1/appointments/12"))


if __name__ == "__main__":
    unittest.main()
