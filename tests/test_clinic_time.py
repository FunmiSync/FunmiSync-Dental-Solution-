"""A clinic's own clock: its "today", its date filters and the times its staff read.

The pages run against in-memory SQLite with the clock frozen at 05:00 UTC on 1 December,
when Los Angeles is still on 30 November and Lagos is already on 1 December, so a UTC day
would count both clinics wrongly. No PostgreSQL, Redis or provider access.
"""
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, frozen_clock, guarded_local_services
configure_test_environment()

from local_database import close_local_session, local_session
from app.models.entities import AppointmentSyncLog, Dso, RegisteredClinics, SyncDirection, SyncStatus, Users
from app.security.encryption import encrypt_secret
from app.services import clinic_time
from app.services.clinic_time import format_local, is_timezone, local_days_in_utc, local_today, same_clock
from app.services.dso_clinic_page_service import build_dso_clinic_list
from app.services.errors import InvalidRequest
from app.services.sync_log_service import (build_clinic_items, build_clinic_level_summary, build_dso_summary,
                                           build_items, build_sync_log_detail)
from clinic_rows import connections

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


def utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


# 21:00 on 30 November in Los Angeles, 06:00 on 1 December in Lagos.
NOW = utc(2026, 12, 1, 5, 0)


async def no_cache(scope, key, ttl_seconds, build):
    return await build()


FrozenClock = frozen_clock(NOW)


class LocalDayTests(unittest.TestCase):
    def test_today_is_the_clinics_own_date(self):
        self.assertEqual(local_today("America/Los_Angeles", at=NOW), date(2026, 11, 30))
        self.assertEqual(local_today("Africa/Lagos", at=NOW), date(2026, 12, 1))
        self.assertEqual(local_today(None, at=NOW), date(2026, 12, 1))  # no timezone: UTC

    def test_a_local_day_runs_from_the_clinics_midnight_to_the_next(self):
        self.assertEqual(local_days_in_utc(date(2026, 12, 1), None, "Africa/Lagos"),
                         (utc(2026, 11, 30, 23), utc(2026, 12, 1, 23)))
        self.assertEqual(local_days_in_utc(None, date(2026, 12, 1), "America/Los_Angeles"),
                         (utc(2026, 12, 1, 8), utc(2026, 12, 2, 8)))
        self.assertEqual(local_days_in_utc(date(2026, 12, 1), date(2026, 12, 3), "UTC"),
                         (utc(2026, 12, 1), utc(2026, 12, 4)))
        self.assertEqual(local_days_in_utc(None, None, "Africa/Lagos", at=NOW),
                         (utc(2026, 11, 30, 23), utc(2026, 12, 1, 23)))

    def test_the_days_the_clocks_change_are_25_and_23_hours_long(self):
        start, end = local_days_in_utc(date(2026, 11, 1), None, "America/New_York")
        self.assertEqual(end - start, timedelta(hours=25))
        start, end = local_days_in_utc(date(2026, 3, 8), None, "America/New_York")
        self.assertEqual(end - start, timedelta(hours=23))

    def test_a_backwards_range_is_refused(self):
        with self.assertRaisesRegex(InvalidRequest, "date_from cannot be after date_to"):
            local_days_in_utc(date(2026, 12, 2), date(2026, 12, 1), "UTC")

    def test_staff_read_times_in_their_clinics_time(self):
        self.assertEqual(format_local(utc(2026, 12, 1, 8), "America/New_York"), "01 Dec 03:00 (America/New_York)")
        self.assertEqual(format_local(utc(2026, 7, 1, 8), "America/New_York"), "01 Jul 04:00 (America/New_York)")
        # SQLite hands back naive datetimes; they are UTC.
        self.assertEqual(format_local(datetime(2026, 12, 1, 8), "Africa/Lagos"), "01 Dec 09:00 (Africa/Lagos)")
        self.assertEqual(format_local(utc(2026, 12, 1, 8), None), "01 Dec 08:00 (UTC)")

    def test_two_names_match_only_when_they_keep_the_same_time_all_year(self):
        self.assertTrue(same_clock("US/Central", "America/Chicago", at=NOW))
        self.assertFalse(same_clock("America/New_York", "America/Chicago", at=NOW))
        # Phoenix keeps Denver's winter time but has no summer time: equal in December, not in June.
        self.assertFalse(same_clock("America/Phoenix", "America/Denver", at=NOW))

    def test_two_zones_whose_clocks_change_at_different_times_do_not_match(self):
        # Each pair agrees today and in six months: two readings took them for one clock, and
        # bookings on the days between would land an hour off.
        self.assertFalse(same_clock("Asia/Jerusalem", "Europe/Athens", at=NOW))  # Friday versus Sunday: 2 days a year
        self.assertFalse(same_clock("Africa/Cairo", "Europe/Athens", at=NOW))  # summer time from April, not March
        # Lebanon changes at its own midnight, Europe at 01:00 UTC: the same day, 3 hours apart,
        # which a reading once a day never sees. Either way round: each clock's changes count.
        self.assertFalse(same_clock("Asia/Beirut", "Europe/Athens", at=NOW))
        self.assertFalse(same_clock("Europe/Athens", "Asia/Beirut", at=NOW))

    def test_the_answer_does_not_depend_on_the_day_it_is_asked(self):
        for week in range(53):
            at = NOW + timedelta(weeks=week)
            with self.subTest(at=at.date()):
                self.assertFalse(same_clock("Asia/Jerusalem", "Europe/Athens", at=at))
                self.assertTrue(same_clock("US/Central", "America/Chicago", at=at))
                self.assertTrue(same_clock("Africa/Lagos", "Africa/Kinshasa", at=at))

    def test_real_timezone_names(self):
        for name, real in (("Africa/Lagos", True), ("US/Central", True), ("Mars/Olympus", False), ("", False),
                           (None, False), ("../etc/passwd", False)):
            with self.subTest(name=name):
                self.assertEqual(is_timezone(name), real)


class PerClinicDayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        owner = Users(id=uuid4(), full_name="owner", email="owner@example.com", password="unused")
        self.dso = Dso(id=uuid4(), name="Coast to Coast", user_id=owner.id)
        self.la = self.clinic("Los Angeles", "America/Los_Angeles", 1)
        self.lagos = self.clinic("Lagos", "Africa/Lagos", 2)
        self.db.add_all([owner, self.dso, self.la, self.lagos])
        # In UTC, LA's 30 November is 08:00 30 Nov to 08:00 1 Dec; Lagos's 1 December is 23:00 30 Nov to 23:00 1 Dec.
        for clinic, at, status in (
            (self.la, utc(2026, 11, 30, 7, 30), SyncStatus.PROCESSED),     # LA 29 Nov 23:30
            (self.la, utc(2026, 11, 30, 20, 0), SyncStatus.PROCESSED),     # LA 30 Nov 12:00
            (self.la, utc(2026, 12, 1, 3, 0), SyncStatus.PROCESSED),       # LA 30 Nov 19:00
            (self.la, utc(2026, 12, 1, 4, 0), SyncStatus.FAILED),          # LA 30 Nov 20:00, not synced
            (self.lagos, utc(2026, 11, 30, 22, 30), SyncStatus.PROCESSED),  # Lagos 30 Nov 23:30
            (self.lagos, utc(2026, 11, 30, 23, 30), SyncStatus.PROCESSED),  # Lagos 1 Dec 00:30
        ):
            self.db.add(AppointmentSyncLog(id=uuid4(), clinic_id=clinic.id, direction=SyncDirection.CRM_TO_OD,
                                           appointment_status="Scheduled", sync_status=status,
                                           change_key=str(uuid4()), started_at=at))
        await self.db.commit()

    def clinic(self, name, tz_name, number):
        return RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=number,
                                 clinic_timezone=tz_name, integrations=connections(), owner_id=self.dso.user_id, dso_id=self.dso.id)

    async def test_the_clinic_list_counts_each_clinics_own_today(self):
        with patch.object(clinic_time, "datetime", FrozenClock), \
                patch("app.services.dso_clinic_page_service.cached", no_cache):
            page = await build_dso_clinic_list(self.db, dso_id=self.dso.id, user_id=uuid4(), search=None,
                                               status_filter=None, limit=50, offset=0)
        # The UTC day (1 December) would have said LA 1, Lagos 0.
        self.assertEqual({row.clinic_name: row.synced_today for row in page.items}, {"Los Angeles": 2, "Lagos": 1})
        self.assertEqual(page.summary.synced_today, 3)

    async def test_the_sync_log_date_filter_follows_each_clinics_calendar(self):
        summary = await build_dso_summary(self.db, self.dso.id, None, date(2026, 11, 30), date(2026, 11, 30))
        self.assertEqual(summary.synced_today, 3)  # LA 12:00 and 19:00; Lagos 23:30
        self.assertEqual(summary.failed, 1)

        items, _ = await build_items(self.db, dso_id=self.dso.id, clinic_id=None, status=None, search=None,
                                     limit=50, date_from=date(2026, 12, 1), date_to=date(2026, 12, 1), cursor=None)
        self.assertEqual([(item.clinic_name, item.started_at.replace(tzinfo=None)) for item in items],
                         [("Lagos", datetime(2026, 11, 30, 23, 30))])

    async def test_a_clinics_today_on_its_own_sync_log(self):
        with patch.object(clinic_time, "datetime", FrozenClock):
            lagos = await build_clinic_level_summary(self.db, self.lagos.id, None, None)
            la = await build_clinic_level_summary(self.db, self.la.id, None, None)
        self.assertEqual((lagos.synced_today, la.synced_today, la.failed), (1, 2, 1))

    async def test_each_sync_log_row_says_which_clock_its_times_are_on(self):
        # The API's times are UTC; the frontend shows each row on its own clinic's clock.
        self.db.expunge_all()  # like a new request: only what the page's queries load is there
        items, _ = await build_items(self.db, dso_id=self.dso.id, clinic_id=None, status=None, search=None,
                                     limit=50, date_from=date(2026, 11, 29), date_to=date(2026, 12, 1), cursor=None)
        self.assertEqual({(item.clinic_name, item.clinic_timezone) for item in items},
                         {("Los Angeles", "America/Los_Angeles"), ("Lagos", "Africa/Lagos")})
        lagos, _ = await build_clinic_items(self.db, clinic_id=self.lagos.id, status=None, search=None, limit=50,
                                            date_from=date(2026, 11, 30), date_to=date(2026, 12, 1), cursor=None)
        self.assertEqual({item.clinic_timezone for item in lagos}, {"Africa/Lagos"})
        detail = await build_sync_log_detail(self.db, dso_id=self.dso.id, sync_log_id=lagos[0].id)
        self.assertEqual(detail.clinic_timezone, "Africa/Lagos")
        # Each row names the clinic's own CRM and dental system, loaded by the page's own queries.
        named = {"crm_to_od": "GoHighLevel -> OpenDental", "od_to_crm": "OpenDental -> GoHighLevel"}
        for item in (*items, *lagos, detail):
            self.assertEqual(item.direction_label, named[item.direction])

    async def test_a_dso_with_no_clinics_sees_nothing(self):
        summary = await build_dso_summary(self.db, uuid4(), None, date(2026, 11, 30), None)
        self.assertEqual((summary.synced_today, summary.failed), (0, 0))


if __name__ == "__main__":
    unittest.main()
