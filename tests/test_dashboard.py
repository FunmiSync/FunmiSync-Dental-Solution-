"""The Overview's numbers (services.dashboard_service): what each one counts, and that a DSO's
team never receives a patient (owner, 2026-12-15)."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from local_database import close_local_session, local_session
from app.domain.appointment_status import BOOKED_IN_CRM, BOOKED_IN_PRACTICE, BROKEN, CANCELLED, COMPLETE, NO_SHOW, SCHEDULED
from app.models.entities import Appointments, Dso, Patients, RegisteredClinics, Users
from app.security.encryption import encrypt_secret, hash_lookup
from app.services import dashboard_service as dashboard
from app.services.booking_rules import count_move
from app.services.crm_appointment_service import learn_visit
from app.services.errors import InvalidRequest
from clinic_rows import connections

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)  # a Tuesday
TODAY = NOW.date()


def wall(day_offset: int, hour: int, minute: int = 0) -> datetime:
    """A time on the clinic's clock (UTC here), day_offset days from today."""
    return datetime.combine(TODAY + timedelta(days=day_offset), datetime.min.time()).replace(hour=hour, minute=minute)


class OutcomeTests(unittest.TestCase):
    def visit(self, status, *, start, changed, kind=None):
        return dashboard.Visit(id=uuid4(), clinic_id=uuid4(), pat_id=uuid4(), status=status, broken_kind=kind,
                               booked_by=None, booked_at=None, times_moved=0, new_patient=None, calendar_id="c",
                               start=start, end=start + timedelta(hours=1), changed_at=changed, created_at=changed)

    def ended(self, visit):
        return dashboard.outcome(visit, now_wall=NOW.replace(tzinfo=None), tz_name="UTC")

    def test_each_way_a_visit_ends(self):
        start = wall(-1, 10)
        at = lambda moment: moment.replace(tzinfo=timezone.utc)
        self.assertEqual(self.ended(self.visit(COMPLETE, start=start, changed=at(start))), "showed")
        self.assertEqual(self.ended(self.visit(SCHEDULED, start=start, changed=at(start))), "not_marked")
        self.assertEqual(self.ended(self.visit(SCHEDULED, start=wall(1, 10), changed=at(start))), "upcoming")
        self.assertEqual(self.ended(self.visit(BROKEN, start=start, changed=at(start), kind=NO_SHOW)), "no_show")
        # Cancelled in the 24 hours before its time: a miss. Earlier: not.
        self.assertEqual(self.ended(self.visit(BROKEN, start=start, changed=at(start - timedelta(hours=3)),
                                               kind=CANCELLED)), "late_cancel")
        self.assertEqual(self.ended(self.visit(BROKEN, start=start, changed=at(start - timedelta(days=3)),
                                               kind=CANCELLED)), "cancelled")
        # Broken after its time, the dental system not saying why: they did not come.
        self.assertEqual(self.ended(self.visit(BROKEN, start=start, changed=at(start + timedelta(hours=2)))), "no_show")
        # Seen broken days later (the first load): FumiSync cannot tell when, so not counted as a miss.
        self.assertEqual(self.ended(self.visit(BROKEN, start=wall(-6, 10), changed=at(start + timedelta(days=1)),
                                               kind=CANCELLED)), "cancelled")

    def test_only_the_four_ranges(self):
        for days in (7, 30, 90, 365):
            self.assertEqual(dashboard.check_range(days), days)
        with self.assertRaises(InvalidRequest):
            dashboard.check_range(14)


class RefilledTests(unittest.TestCase):
    def visit(self, start, minutes, *, status=SCHEDULED, booked=None):
        changed = (booked or NOW) - timedelta(days=1)
        return dashboard.Visit(id=uuid4(), clinic_id=uuid4(), pat_id=uuid4(), status=status, broken_kind=None,
                               booked_by=None, booked_at=booked or NOW, times_moved=0, new_patient=None, calendar_id="c",
                               start=start, end=start + timedelta(minutes=minutes), changed_at=changed, created_at=changed)

    def test_time_two_new_visits_share_is_counted_once(self):
        freed = self.visit(wall(-1, 10), 60, status=BROKEN)
        freed.changed_at = NOW - timedelta(days=2)
        both_halves = [self.visit(wall(-1, 10), 30), self.visit(wall(-1, 10), 30)]  # one chair, two bookings
        self.assertEqual(dashboard._refilled_minutes(freed, [freed, *both_halves]), 30)
        overlapping = [self.visit(wall(-1, 10), 40), self.visit(wall(-1, 10, 20), 30)]  # 10:00-10:40, 10:20-10:50
        self.assertEqual(dashboard._refilled_minutes(freed, [freed, *overlapping]), 50)
        apart = [self.visit(wall(-1, 9, 30), 45), self.visit(wall(-1, 10, 45), 60)]  # 10:00-10:15 and 10:45-11:00
        self.assertEqual(dashboard._refilled_minutes(freed, [freed, *apart]), 30)
        booked_before = [self.visit(wall(-1, 10), 60, booked=NOW - timedelta(days=3))]  # there before it broke
        self.assertEqual(dashboard._refilled_minutes(freed, [freed, *booked_before]), 0)


class TrackingTests(unittest.TestCase):
    def test_a_move_is_counted_when_the_time_changes_only(self):
        row = SimpleNamespace(start_time="", times_moved=0)
        count_move(row, "2026-12-20 10:00:00")  # its first time: not a move
        row.start_time = "2026-12-20 10:00:00"
        count_move(row, "2026-12-20 10:00:00")  # the same time coming back from the other system
        count_move(row, "2026-12-21 09:00:00")
        self.assertEqual(row.times_moved, 1)

    def test_a_first_visit_is_kept_once_known(self):
        row = SimpleNamespace(new_patient=True, booked_at=None)
        entered = NOW - timedelta(days=9)
        learn_visit(row, SimpleNamespace(new_patient=False), entered)  # booked by FumiSync: the system says not new
        self.assertTrue(row.new_patient)
        self.assertEqual(row.booked_at, entered)
        row = SimpleNamespace(new_patient=None, booked_at=NOW)
        learn_visit(row, SimpleNamespace(new_patient=True), entered)
        self.assertTrue(row.new_patient)
        self.assertEqual(row.booked_at, NOW)  # a known booking time is not replaced


class DashboardTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        self.user = Users(id=uuid4(), full_name="owner", email="owner@example.com", password="unused")
        self.dso = Dso(id=uuid4(), name="Bright Smiles", user_id=self.user.id)
        self.db.add_all([self.user, self.dso])
        await self.db.commit()

    def clinic(self, name, number, dso=None):
        clinic = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=number,
                                   clinic_timezone="UTC", integrations=connections(webhook_secret="secret"),
                                   owner_id=self.user.id, dso_id=(dso or self.dso).id,
                                   operatory_calendar_map={"Scheduled": [{"calendar_id": "c", "operatories": [1]}]})
        self.db.add(clinic)
        return clinic

    def patient(self, clinic, first, last, phone="+15550100"):
        contact = str(uuid4())
        row = Patients(id=uuid4(), clinic_id=clinic.id, FName=encrypt_secret(first), LName=encrypt_secret(last),
                       Gender=encrypt_secret("Unknown"), phone=encrypt_secret(phone), contact_id=encrypt_secret(contact),
                       contact_id_hash=hash_lookup(contact))
        self.db.add(row)
        return row

    def visit(self, clinic, patient, start, *, status=SCHEDULED, minutes=60, kind=None, changed=None, by=BOOKED_IN_CRM,
              booked=None, moved=0, new=None, calendar="cal-1"):
        row = Appointments(id=uuid4(), clinic_id=clinic.id, pat_id=patient.id, event_id=str(uuid4()), status=status,
                           start_time=start.strftime("%Y-%m-%d %H:%M:%S"),
                           end_time=(start + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S"),
                           date=start.date().isoformat(), calendar_id=calendar, broken_kind=kind,
                           status_changed_at=changed or start.replace(tzinfo=timezone.utc),
                           booked_by=by, booked_at=booked, times_moved=moved, new_patient=new,
                           created_at=booked or (start - timedelta(days=3)).replace(tzinfo=timezone.utc))
        self.db.add(row)
        return row


class ClinicDashboardTests(DashboardTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.downtown = self.clinic("Downtown Dental", 1)
        self.ada = self.patient(self.downtown, "Ada", "Obi")
        utc = lambda moment: moment.replace(tzinfo=timezone.utc)
        # Today is Tuesday: day -1 is Monday, -3 Saturday. Bookings this week, all in opening
        # hours but one on Saturday night: by marketing, and one by the front desk.
        self.visit(self.downtown, self.ada, wall(5, 9), booked=utc(wall(-3, 22)))           # Sat night: closed
        self.visit(self.downtown, self.ada, wall(6, 9), booked=utc(wall(-4, 11)))
        self.visit(self.downtown, self.ada, wall(6, 11), booked=utc(wall(-1, 10)), by=BOOKED_IN_PRACTICE)
        self.visit(self.downtown, self.ada, wall(8, 9), booked=utc(wall(-9, 10)))           # the week before
        # Visits this week: 3 showed, 1 no-show (60 min), 1 late cancel (30 min, 20 of it refilled).
        for day in (-1, -2, -3):
            self.visit(self.downtown, self.ada, wall(day, 9), status=COMPLETE, booked=utc(wall(day - 3, 11)))
        self.visit(self.downtown, self.ada, wall(-1, 14), status=BROKEN, kind=NO_SHOW, booked=utc(wall(-30, 9)))
        self.visit(self.downtown, self.ada, wall(-1, 16), status=BROKEN, kind=CANCELLED, minutes=30,
                   changed=utc(wall(-1, 8)), booked=utc(wall(-10, 9)), by=BOOKED_IN_PRACTICE)
        self.visit(self.downtown, self.ada, wall(-1, 16), status=COMPLETE, minutes=20, booked=utc(wall(-1, 9)))
        # Last week: 1 showed, 1 no-show.
        self.visit(self.downtown, self.ada, wall(-8, 9), status=COMPLETE, booked=utc(wall(-12, 9)))
        self.visit(self.downtown, self.ada, wall(-9, 9), status=BROKEN, kind=NO_SHOW, booked=utc(wall(-12, 9)))
        await self.db.commit()

    async def build(self, days=7):
        return await dashboard.build_clinic_dashboard(self.db, self.downtown, days=days, now=NOW)

    async def test_bookings_are_counted_by_who_booked_them_and_when(self):
        page = await self.build()
        totals = page.totals
        # Marketing: two coming visits, the three that showed, the refill. The others were booked
        # before the week: the week before has four (days -12, -12, -10, -9).
        self.assertEqual((totals.booked_crm, totals.booked_practice, totals.booked_unknown), (6, 1, 0))
        self.assertEqual(totals.previous_bookings, 4)
        self.assertEqual(totals.booked_while_closed, 1)
        self.assertEqual(totals.booked_while_closed_by_crm, 1)
        self.assertEqual(sum(d.booked_crm + d.booked_practice + d.booked_unknown for d in page.daily), totals.bookings)
        self.assertEqual(len(page.daily), 7)
        self.assertEqual((page.start, page.end), (TODAY - timedelta(days=6), TODAY))

    async def test_showed_up_counts_late_cancels_as_misses(self):
        totals = (await self.build()).totals
        # 4 showed (3 + the refill), 1 no-show, 1 late cancel.
        self.assertEqual(totals.show_rate, round(4 / 6 * 100, 1))
        self.assertEqual(totals.previous_show_rate, 50.0)
        self.assertEqual((totals.no_shows, totals.previous_no_shows), (1, 1))
        self.assertEqual(totals.show_rate_practice, 0.0)   # its one counted visit was the late cancel
        self.assertEqual((totals.counted, totals.counted_crm, totals.counted_practice), (6, 5, 1))

    async def test_chair_time_lost_is_freed_minus_refilled(self):
        totals = (await self.build()).totals
        self.assertEqual(totals.freed_minutes, 90)
        self.assertEqual(totals.refilled_minutes, 20)
        self.assertEqual(totals.lost_minutes, 70)

    async def test_patterns_read_the_last_90_days(self):
        patterns = (await self.build()).patterns
        self.assertEqual(patterns.days, 90)
        self.assertEqual(patterns.visits, 8)
        lead = {b.bucket: (b.visits, b.missed) for b in patterns.lead_time}
        self.assertEqual(lead["3_4_weeks"], (1, 1))  # the no-show, booked 29 days ahead
        monday_2_to_4 = [c for c in patterns.heatmap if c.weekday == 0 and c.band == 3]
        self.assertEqual((monday_2_to_4[0].visits, monday_2_to_4[0].missed), (1, 1))  # the no-show at 2 PM

    async def test_the_call_list_names_the_clinics_own_patients_with_their_reasons(self):
        risky = self.patient(self.downtown, "Jordan", "Carter", phone="+15550199")
        self.visit(self.downtown, risky, wall(-20, 9), status=BROKEN, kind=NO_SHOW)
        self.visit(self.downtown, risky, wall(1, 8, 30), booked=(NOW - timedelta(days=36)))
        calm = self.patient(self.downtown, "Calm", "Person")
        self.visit(self.downtown, calm, wall(1, 10), booked=(NOW - timedelta(days=30)))  # one weak sign only
        await self.db.commit()
        calls = (await self.build()).call_list
        names = [c.patient_name for c in calls]
        self.assertNotIn("Calm Person", names)
        jordan = calls[names.index("Jordan Carter")]
        self.assertEqual(jordan.phone, "+15550199")
        self.assertEqual([r.code for r in jordan.reasons], ["missed_last", "booked_ahead"])
        self.assertEqual(jordan.start, f"{TODAY + timedelta(days=1)}T08:30")
        self.assertEqual(calls, sorted(calls, key=lambda c: c.start))  # soonest first


class DsoDashboardTests(DashboardTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.north = self.clinic("Northside", 1)
        self.west = self.clinic("Westside", 2)
        other_owner = Users(id=uuid4(), full_name="other", email="other@example.com", password="unused")
        other_dso = Dso(id=uuid4(), name="Other", user_id=other_owner.id)
        self.db.add_all([other_owner, other_dso])
        self.elsewhere = self.clinic("Elsewhere", 3, dso=other_dso)
        for clinic, missed in ((self.north, 0), (self.west, 2), (self.elsewhere, 5)):
            patient = self.patient(clinic, "Secret", "Patientname", phone="+15559999")
            self.visit(clinic, patient, wall(-1, 9), status=COMPLETE, booked=NOW - timedelta(days=4))
            for day in range(missed):
                self.visit(clinic, patient, wall(-2 - day, 9), status=BROKEN, kind=NO_SHOW, booked=NOW - timedelta(days=9))
            self.visit(clinic, patient, wall(1, 9), booked=NOW - timedelta(days=40), moved=3)
        await self.db.commit()

    async def test_the_group_adds_up_its_own_clinics_only(self):
        page = await dashboard.build_dso_dashboard(self.db, self.dso.id, days=7, now=NOW)
        self.assertEqual([c.clinic_name for c in page.clinics], ["Northside", "Westside"])
        self.assertEqual(page.totals.no_shows, 2)
        self.assertEqual(page.totals.show_rate, 50.0)  # 2 showed, 2 missed
        self.assertEqual(page.totals.counted, 4)
        self.assertEqual([c.totals.counted for c in page.clinics], [1, 3])
        self.assertEqual([c.totals.show_rate for c in page.clinics], [100.0, round(1 / 3 * 100, 1)])
        self.assertEqual(sum(d.no_shows for d in page.daily), 2)

    async def test_no_patient_reaches_the_dso(self):
        page = await dashboard.build_dso_dashboard(self.db, self.dso.id, days=30, now=NOW)
        sent = json.dumps(page.model_dump(mode="json"))
        for secret in ("Secret", "Patientname", "+15559999", "call_list", "patient"):
            self.assertNotIn(secret, sent)

    async def test_the_dso_never_reads_a_patient_row(self):
        seen = []
        from sqlalchemy import event

        def record(conn, cursor, statement, *args):
            seen.append(statement)
        event.listen(self.engine.sync_engine, "before_cursor_execute", record)
        self.addCleanup(event.remove, self.engine.sync_engine, "before_cursor_execute", record)
        await dashboard.build_dso_dashboard(self.db, self.dso.id, days=30, now=NOW)
        self.assertFalse([s for s in seen if "FROM patients" in s])


if __name__ == "__main__":
    unittest.main()
