"""The per-clinic line of CRM events (SQLite, a fake lock and a fake OpenDental only).

The fake OpenDental behaves like the real one where it matters: it remembers the
patients and appointments it creates, it can be down or reject the clinic's keys, and
it can create an appointment and then lose the reply, which is what a timed-out booking is.
"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import delete, func, select, update

from local_database import close_local_session, local_session
from app.infrastructure.clinic_lock import ClinicBusyError
from app.infrastructure.providers.opendental import OpenDentalAuthError, OpenDentalRequestError, OpenDentalUnavailableError
from app.infrastructure import line_queue
from app.infrastructure.queue import appointments_queue
from app.infrastructure.workers import appointments as worker
from app.security.encryption import decode_json_secret
from app.services import clinic_line as line
from app.services.audit_logs import support
from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ghl.client import GhlUnavailableError
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.client import (
    OpenDentalBusyError, OpenDentalNotFoundError, OpenDentalNotReachedError,
)
from app.infrastructure import pacer
from app.models.entities import (
    AlertEmail, AppointmentSyncLog, Appointments, ExternalOperation, InboundEvent, RegisteredClinics, RoleAssignment, RoleType,
    Patients, ScopeType, SyncAlert, SyncDirection, SyncFailureSource, SyncStatus, UserNotification, Users,
)
from app.schemas.api import AppointmentRequest, patient_model
from app.services.external_operations import OutcomeNeedsPerson, OutcomeNotKnownYet
from app.services.patient_creation import PatientService
from app.services.appointment_service import AppointmentService, ClinicProblem
from app.security.encryption import encrypt_json_secret, encrypt_secret
from app.services import alert_emails, clinic_health, notification_service, sync_alerts
from app.services.appointment_sync_log_helper import AppointmentSyncLogService, SyncLogInput
from app.services.errors import Conflict, NotFound
from clinic_rows import connections

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


def now():
    return datetime.now(timezone.utc)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class FakeOpenDental:
    def __init__(self):
        self.patients = {}
        self.chairs = {1: [], 2: []}
        self.next_apt_num = 500
        self.down = False
        self.keys_rejected = False
        self.lose_reply_to_next_create = False
        self.lose_reply_to_next_patient = False
        self.cannot_reach_next_create = False
        self.refuse_last_names = set()
        self.break_last_names = set()
        self.creates = []
        self.updates = []
        self.notes = []
        self.searches = 0  # every attempt starts with a patient search: this counts the attempts
        self.ignores_offset = False  # an OpenDental that sends the first page whatever Offset says
        self.sends_null = set()  # "chairs", "patients": answer those reads with null, not a list
        self.clock_ahead = timedelta(0)  # how far OpenDental's clock runs ahead of ours
        self.busy = None  # seconds: every call answers 429 with this Retry-After (True: without one)
        self.busy_on_next_create = False  # the next booking alone answers 429: nothing was booked
        self.priorities = []  # the pace's priority at each patient search (one per attempt)

    def now(self, ago=timedelta(0)):
        """OpenDental's clock, in the clinic's local time (this clinic is on UTC), as it writes it."""
        return (datetime.now(timezone.utc) + self.clock_ahead - ago).strftime("%Y-%m-%d %H:%M:%S")

    def find(self, apt_num):
        """(chair, appointment) for this AptNum, or (None, None)."""
        for chair, rows in self.chairs.items():
            for appointment in rows:
                if appointment["AptNum"] == apt_num:
                    return chair, appointment
        return None, None

    def _answer(self):
        if self.busy is not None:
            raise OpenDentalBusyError("OpenDental asked FumiSync to slow down",
                                      retry_after=None if self.busy is True else self.busy)
        if self.down:
            raise OpenDentalUnavailableError("OpenDental connection failed")
        if self.keys_rejected:
            raise OpenDentalAuthError("OpenDental rejected clinic credentials")

    async def search_patients(self, last_name, date_of_birth, *, offset=0):
        self.searches += 1
        self.priorities.append(pacer.priority())
        self._answer()
        if last_name in self.refuse_last_names:
            raise OpenDentalRequestError("OpenDental rejected the request")
        if last_name in self.break_last_names:
            raise RuntimeError("unexpected reply")
        if "patients" in self.sends_null:
            return None
        rows = [p for p in self.patients.values() if p["LName"] == last_name and p["Birthdate"] == date_of_birth]
        offset = 0 if self.ignores_offset else offset
        return rows[offset:offset + 100]  # OpenDental's page: at most 100 rows

    async def create_patient(self, patient_data):
        self._answer()
        pat_num = 100 + len(self.patients) + 1
        self.patients[pat_num] = {"PatNum": pat_num, "FName": patient_data.FName, "LName": patient_data.LName,
                                  "Birthdate": patient_data.Birthdate}
        if self.lose_reply_to_next_patient:
            self.lose_reply_to_next_patient = False
            raise OpenDentalUnavailableError("OpenDental connection failed")  # added; the reply was lost
        return {"PatNum": pat_num}

    async def get_appointments_in_operatory(self, op, start, end, *, offset=0):
        self._answer()
        if "chairs" in self.sends_null:
            return None
        rows = [a for a in self.chairs[int(op)] if a["AptDateTime"][:10] == start]
        offset = 0 if self.ignores_offset else offset
        return rows[offset:offset + 100]  # OpenDental's page: at most 100 rows

    async def get_patient_appointments(self, patient_num, *, offset=0):
        rows = [a for chair in self.chairs.values() for a in chair if str(a["PatNum"]) == str(patient_num)]
        return rows[offset:offset + 100]

    def move(self, apt_num, *, chair=None, start=None, status=None, ago=timedelta(0)):
        """Clinic staff change an appointment in the dental system (ago: how long before now)."""
        old_chair, appointment = self.find(apt_num)
        self.chairs[old_chair].remove(appointment)
        appointment["AptDateTime"] = start or appointment["AptDateTime"]
        appointment["AptStatus"] = status or appointment["AptStatus"]
        appointment["DateTStamp"] = self.now(ago)
        self.chairs[chair or old_chair].append(appointment)

    def delete(self, apt_num):
        chair, appointment = self.find(apt_num)
        self.chairs[chair].remove(appointment)

    async def get_patient(self, PatNum):
        self._answer()
        return self.patients.get(int(PatNum)) or {"PatNum": int(PatNum), "FName": "Ann", "LName": "Ola",
                                                  "Birthdate": "1990-01-01"}

    async def get_appointment(self, Aptnum):
        self._answer()
        chair, appointment = self.find(Aptnum)
        if appointment is None:
            raise OpenDentalNotFoundError("OpenDental has no such record")
        return {"AptStatus": "Scheduled", **appointment, "Op": chair, "serverDateTime": self.now()}

    async def create_appointments(self, appointment_data):
        self._answer()
        if self.cannot_reach_next_create:
            self.cannot_reach_next_create = False
            raise OpenDentalNotReachedError("OpenDental could not be reached")  # nothing was sent
        if self.busy_on_next_create:
            self.busy_on_next_create = False
            raise OpenDentalBusyError("OpenDental asked FumiSync to slow down", retry_after=20)  # nothing booked
        appointment = {"AptNum": self.next_apt_num, "PatNum": appointment_data.PatNum, "Note": appointment_data.Note,
                       "AptDateTime": appointment_data.AptDateTime, "Pattern": appointment_data.Pattern,
                       "AptStatus": appointment_data.AptStatus, "SecDateTEntry": self.now(), "DateTStamp": self.now()}
        self.next_apt_num += 1
        self.chairs[int(appointment_data.Op)].append(appointment)
        self.creates.append(appointment)
        if self.lose_reply_to_next_create:
            self.lose_reply_to_next_create = False
            raise TimeoutError("no answer")  # created, but our side never heard back
        return {"AptNum": appointment["AptNum"]}

    async def update_appointment(self, Aptnum, appointment_data):
        self._answer()
        chair, appointment = self.find(Aptnum)
        if appointment is None:
            raise OpenDentalNotFoundError("OpenDental has no such record")
        self.chairs[chair].remove(appointment)
        appointment.update(Pattern=appointment_data.Pattern, AptDateTime=appointment_data.AptDateTime,
                           AptStatus=appointment_data.AptStatus, DateTStamp=self.now())
        self.chairs[int(appointment_data.Op)].append(appointment)
        self.updates.append((Aptnum, appointment_data))
        return {}

    async def update_appointment_note(self, Aptnum, note):
        self._answer()
        self.find(Aptnum)[1]["DateTStamp"] = self.now()
        self.notes.append((Aptnum, note))
        return {}

    async def create_commslog(self, comms_logs):
        self._answer()

    async def create_pops(self, pops):
        self._answer()

    def occupy(self, chair, start):
        """Someone else's appointment in that chair on 2026-12-01."""
        self.chairs[chair].append({"AptNum": 9000 + len(self.chairs[chair]), "PatNum": 1, "Pattern": "XXXXXX",
                                   "AptDateTime": f"2026-12-01 {start}:00"})

    def fill_a_page(self, chair):
        """100 five-minute appointments in that chair from 10:00 on 2026-12-01: OpenDental's first page."""
        first = datetime(2026, 12, 1, 10)
        self.chairs[chair] += [{"AptNum": 8000 + n, "PatNum": 1, "Pattern": "X",
                                "AptDateTime": (first + timedelta(minutes=5 * n)).strftime("%Y-%m-%d %H:%M:%S")}
                               for n in range(100)]


class FakeLocks:
    """Stands in for the PostgreSQL advisory lock: one holder per clinic."""

    def __init__(self):
        self.held = set()
        self.before_release = None  # runs once, while the lock is still held

    def __call__(self, db, clinic_id):
        return self._hold(clinic_id)

    @asynccontextmanager
    async def _hold(self, clinic_id):
        if clinic_id in self.held:
            raise ClinicBusyError("Clinic synchronization is already processing another event")
        self.held.add(clinic_id)
        try:
            yield
        finally:
            hook, self.before_release = self.before_release, None
            if hook:
                await hook()
            self.held.discard(clinic_id)


class ClinicLineTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        # Registered at once, so a setup that fails later still closes the database
        # (an open one keeps a thread alive and the test run never exits).
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        self.od = FakeOpenDental()
        self.locks = FakeLocks()
        self.wake = AsyncMock()
        self.email = AsyncMock()
        self.ring_emails = AsyncMock()
        # The CRM's location timezone, asked before a clinic's changes are sent: the clinic's
        # own unless a test says otherwise (CrmClockTests).
        self.crm_timezone = AsyncMock(side_effect=lambda **_: self.clinic.clinic_timezone)

        @asynccontextmanager
        async def session():
            yield self.db

        self.patches = [
            patch.object(worker, "worker_session", session),
            patch.object(worker, "clinic_sync_lock", self.locks),
            patch.object(line_queue, "wake_clinic", self.wake),
            patch.object(line, "practice_system_for", lambda clinic: OpenDentalPractice(self.od)),
            patch.object(GhlCrm, "account_timezone", self.crm_timezone),
            patch.object(alert_emails, "send_email", self.email),
            patch.object(line_queue, "ring_alert_emails", self.ring_emails),
            patch("app.services.appointment_sync_log_helper.publish_sync_log_changed", AsyncMock()),
        ] + [patch(f"app.services.appointment_service.{name}", AsyncMock(return_value=None)) for name in (
            "set_operatory_day_appointments_cached",
            "invalidate_operatory_day_cache")]
        for active in self.patches:
            active.start()
            self.addCleanup(active.stop)

        self.owner = await self.user("owner")
        self.clinic = RegisteredClinics(
            id=uuid4(), crm_type="ghl", clinic_name="Sunrise", clinic_number=1, clinic_timezone="UTC",
            integrations=connections(), owner_id=self.owner.id,
            operatory_calendar_map={"Scheduled": [{"calendar_id": "calendar", "operatories": [1, 2]}]})
        self.db.add(self.clinic)
        await self.db.commit()
        self.arrivals = now() - timedelta(minutes=30)

    async def user(self, name, role=None):
        user = Users(id=uuid4(), full_name=name, email=f"{name}@clinic.example", password="x")
        self.db.add(user)
        await self.db.commit()
        if role is not None:
            self.db.add(RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.CLINIC, role=role,
                                       clinic_id=self.clinic.id, is_active=True))
            await self.db.commit()
        return user

    async def event(self, first_name, last_name, start, *, appointment="", end=None, received_at=None,
                    note="", calendar="calendar", commslog="", contact=""):
        """A CRM event, saved the way the webhook saves it."""
        self.arrivals += timedelta(seconds=10)
        payload = {
            "event_id": appointment or f"appointment-{last_name}", "contact_id": contact or f"contact-{last_name}",
            "first_name": first_name, "last_name": last_name, "BirthDate": "1990-01-01", "Gender": "Male",
            "Date": "2026-12-01", "start_time": start, "end_time": end or start.replace(":00", ":30"),
            "status": "Scheduled", "calendar_id": calendar, "commslog": commslog, "pop_up": "", "Note": note,
            "Notes": None, "WirelessPhone": "000", "Email": "patient@example.com",
        }
        sync_log = await AppointmentSyncLogService(self.db).get_or_create_sync_log(SyncLogInput(
            clinic_id=self.clinic.id, inbound_event_id=None, pat_id=None, appointment_id=None,
            contact_id=payload["contact_id"], event_id=payload["event_id"], apt_num=None,
            patient_name=f"{first_name} {last_name}", date_str=payload["Date"], start_str=start,
            end_str=payload["end_time"], appointment_status="Scheduled", direction=SyncDirection.CRM_TO_OD,
            payload=payload))
        row = InboundEvent(clinic_id=self.clinic.id, crm_type="ghl", event_id=payload["event_id"],
                           contact_id=encrypt_secret(payload["contact_id"]), payload=encrypt_json_secret(payload),
                           processing_status="queued", received_at=received_at or self.arrivals, sync_log_id=sync_log.id)
        self.db.add(row)
        await self.db.commit()
        return row

    async def run_line(self, **options):
        """The clinic's line, then the email job it rang: what the worker does."""
        result = await worker.work_through_clinic(self.clinic.id, **options)
        await worker.send_alert_emails()
        return result

    async def reload(self, row):
        await self.db.refresh(row)
        return row

    async def fresh_clinic(self):
        return await self.db.get(RegisteredClinics, self.clinic.id, populate_existing=True)

    async def sync_log(self, event):
        return await self.db.get(AppointmentSyncLog, event.sync_log_id, populate_existing=True)

    async def alerts(self):
        return (await self.db.scalars(select(SyncAlert).execution_options(populate_existing=True))).all()

    async def notifications(self):
        return (await self.db.scalars(select(UserNotification))).all()

    async def due_now(self, *rows):
        """Let time pass: every wait is over."""
        for row in rows:
            row.next_attempt_at = now() - timedelta(seconds=1)
        clinic = await self.fresh_clinic()
        if clinic.sync_paused_until:
            clinic.sync_paused_until = now() - timedelta(seconds=1)
        await self.db.commit()
        await self.emails_due()

    async def emails_due(self):
        """Every email waiting for its next try is due now."""
        await self.db.execute(update(AlertEmail).where(AlertEmail.next_attempt_at.is_not(None))
                              .values(next_attempt_at=now() - timedelta(seconds=1)))
        await self.db.commit()


class OrderTests(ClinicLineTestCase):
    async def test_events_go_to_opendental_in_the_order_they_arrived(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")

        result = await self.run_line()

        self.assertEqual(result, {"status": "done", "handled": 2})
        self.assertEqual([a["AptDateTime"] for a in self.od.creates], ["2026-12-01 09:00:00", "2026-12-01 10:00:00"])
        for event in (john, mary):
            self.assertEqual((await self.reload(event)).processing_status, "processed")
            self.assertEqual((await self.sync_log(event)).sync_status, SyncStatus.PROCESSED)

    async def test_a_busy_clinic_is_left_to_the_worker_already_on_it(self):
        john = await self.event("John", "Ade", "09:00")
        self.locks.held.add(self.clinic.id)

        self.assertEqual(await self.run_line(), {"status": "busy", "handled": 0})

        john = await self.reload(john)
        self.assertEqual((john.processing_status, john.attempt_count), ("queued", 0))  # no retry used up
        self.assertEqual(self.od.creates, [])

    async def test_an_event_that_arrives_as_the_worker_finishes_is_not_stranded(self):
        await self.event("John", "Ade", "09:00")
        arrived = {}

        async def webhook_while_lock_is_held():
            # Its own job would find the clinic busy and leave; only "look once more" saves it.
            arrived["mary"] = await self.event("Mary", "Bello", "10:00")
        self.locks.before_release = webhook_while_lock_is_held

        result = await self.run_line()

        self.assertEqual(result["handled"], 2)
        self.assertEqual((await self.reload(arrived["mary"])).processing_status, "processed")

    async def test_a_full_turn_hands_the_worker_to_other_clinics(self):
        events = [await self.event(name, name, f"{hour}:00") for name, hour in (("Ada", 9), ("Ben", 10), ("Cy", 11))]

        result = await self.run_line(batch_size=2)

        self.assertEqual(result, {"status": "more waiting", "handled": 2})
        self.wake.assert_awaited_once_with(self.clinic.id)  # back of the queue, behind other clinics
        self.assertEqual((await self.reload(events[2])).processing_status, "queued")

    def test_an_older_job_from_before_the_line_just_wakes_the_clinic(self):
        # Jobs already in Redis name process_crm_load_job with the old arguments.
        with patch.object(worker, "work_through_clinic_job", return_value="done") as line:
            self.assertEqual(worker.process_crm_load_job(self.clinic.id, "ghl", {"encrypted_payload": "old"}, uuid4()), "done")
        line.assert_called_once_with(self.clinic.id)

    async def test_old_events_are_still_sent_however_old(self):
        april = await self.event("John", "Ade", "09:00", received_at=now() - timedelta(days=200))
        await self.run_line()
        self.assertEqual((await self.reload(april)).processing_status, "processed")
        self.assertEqual(len(self.od.creates), 1)

    async def test_a_disabled_clinics_events_wait_until_it_is_enabled(self):
        john = await self.event("John", "Ade", "09:00")
        clinic = await self.fresh_clinic()
        clinic.is_disabled = True
        await self.db.commit()

        self.assertEqual((await self.run_line())["handled"], 0)
        self.assertEqual((await self.reload(john)).processing_status, "queued")  # kept, untouched
        self.assertEqual(self.od.patients, {})

        clinic.is_disabled = False
        await self.db.commit()
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")

    async def test_an_event_left_processing_by_a_dead_worker_is_picked_up(self):
        john = await self.event("John", "Ade", "09:00")
        john.processing_status = "processing"  # its worker died mid-event; nobody holds the lock now
        await self.db.commit()
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")


class OpenDentalDownTests(ClinicLineTestCase):
    async def test_an_outage_pauses_the_line_without_using_retries(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.od.down = True

        result = await self.run_line()

        self.assertEqual(result["handled"], 1)  # John's attempt found the outage; Mary was not tried
        john, mary = await self.reload(john), await self.reload(mary)
        self.assertEqual((john.processing_status, john.attempt_count), ("waiting", 0))
        self.assertEqual(mary.processing_status, "queued")
        clinic = await self.fresh_clinic()
        self.assertEqual(clinic.od_health_status, "unreachable")
        paused_until = utc(clinic.sync_paused_until)
        self.assertAlmostEqual((paused_until - now()).total_seconds(), 120, delta=5)
        self.wake.assert_awaited_once_with(self.clinic.id, at=paused_until)
        log = await self.sync_log(john)
        self.assertEqual((log.sync_status, log.is_billable), (SyncStatus.QUEUED, False))
        self.assertEqual(log.reason, "Waiting for OpenDental to answer again")
        self.assertEqual(await self.alerts(), [])  # a short outage alerts nobody

    async def test_the_line_carries_on_in_order_once_opendental_answers(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.od.down = True
        await self.run_line()

        self.od.down = False
        await self.due_now()
        await self.run_line()

        self.assertEqual([a["AptDateTime"][11:16] for a in self.od.creates], ["09:00", "10:00"])
        self.assertEqual([(await self.reload(e)).processing_status for e in (john, mary)], ["processed", "processed"])
        clinic = await self.fresh_clinic()
        self.assertEqual((clinic.od_health_status, clinic.sync_paused_until), ("ok", None))

    async def test_a_paused_line_does_not_call_opendental_before_its_time(self):
        await self.event("John", "Ade", "09:00")
        self.od.down = True
        await self.run_line()
        self.od.down = False  # back, but the pause has not ended yet

        self.assertEqual((await self.run_line())["handled"], 0)
        self.assertEqual(self.od.creates, [])

    async def test_an_outage_over_an_hour_alerts_the_clinic_and_closes_when_it_ends(self):
        await self.user("manager", RoleType.MANAGER)
        john = await self.event("John", "Ade", "09:00")
        clinic = await self.fresh_clinic()
        since = now() - timedelta(hours=2)
        clinic.od_health_status, clinic.od_health_changed_at = "unreachable", since
        clinic.clinic_timezone = "Africa/Lagos"
        await self.db.commit()
        self.od.down = True

        await self.run_line()

        [alert] = await self.alerts()
        self.assertEqual((alert.audience, alert.code), ("clinic", "practice_unreachable"))
        # In the clinic's own time, which the manager's email repeats.
        lagos = since.astimezone(ZoneInfo("Africa/Lagos"))
        self.assertIn(f"OpenDental has not answered since {lagos:%d %b %H:%M} (Africa/Lagos)", alert.message)
        self.email.assert_awaited_once()

        self.od.down = False
        await self.due_now()
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        self.assertIsNotNone((await self.reload(alert)).resolved_at)

    def test_the_wait_between_tries_grows_with_the_outage(self):
        clinic = SimpleNamespace(od_health_status="ok", od_health_changed_at=None, od_health_reason=None,
                                 sync_paused_until=None)
        start = now()
        waits = []
        for minutes in (0, 20, 90):
            at = start + timedelta(minutes=minutes)
            waits.append((clinic_health.mark_od_unreachable(clinic, reason="down", at=at) - at).total_seconds() / 60)
        self.assertEqual(waits, [2, 5, 15])
        self.assertEqual(clinic.od_health_changed_at, start)  # "unreachable since" keeps the first time

    def test_the_clinic_list_flags_an_outage_after_an_hour(self):
        from app.services.dso_clinic_page_service import clinic_attention_reason
        since = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
        self.clinic.od_health_status, self.clinic.od_health_changed_at = "unreachable", since
        self.clinic.clinic_timezone = "America/New_York"  # staff read their own time: 08:00 UTC is 03:00 there
        with patch("app.services.dso_clinic_page_service.has_invalid_clinic_config", return_value=False):
            self.assertIsNone(clinic_attention_reason(self.clinic, since + timedelta(minutes=59)))
            self.assertEqual(clinic_attention_reason(self.clinic, since + timedelta(hours=2)),
                             "OpenDental has not answered since 01 Dec 03:00 (America/New_York)")


class OpenDentalBusyTests(ClinicLineTestCase):
    """OpenDental asked FumiSync to slow down (429), or its database had no free turn in time. Never
    an outage: another program's burst on the same server must not look like OpenDental down."""

    async def test_the_line_waits_as_long_as_opendental_asks_without_using_a_retry(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.od.busy = 40

        result = await self.run_line()

        self.assertEqual(result["handled"], 1)  # the whole line waits, not only John's change
        john, mary = await self.reload(john), await self.reload(mary)
        self.assertEqual((john.processing_status, john.attempt_count), ("waiting", 0))
        self.assertEqual(mary.processing_status, "queued")
        clinic = await self.fresh_clinic()
        paused_until = utc(clinic.sync_paused_until)
        self.assertAlmostEqual((paused_until - now()).total_seconds(), 40, delta=5)
        self.wake.assert_awaited_once_with(self.clinic.id, at=paused_until)
        log = await self.sync_log(john)
        self.assertEqual((log.sync_status, log.is_billable), (SyncStatus.QUEUED, False))
        self.assertEqual(log.reason, "Waiting its turn with OpenDental; it goes in a moment")

    async def test_it_is_never_an_outage_and_alerts_nobody(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.busy = 40
        for _ in range(8):  # far more than the retries a failure gets, and over an hour of waits
            await self.run_line()
            await self.due_now()

        john = await self.reload(john)
        self.assertEqual((john.processing_status, john.attempt_count), ("waiting", 0))  # never the dead queue
        clinic = await self.fresh_clinic()
        self.assertNotEqual(clinic.od_health_status, "unreachable")
        self.assertIsNone(clinic.od_health_changed_at)
        self.assertEqual(await self.alerts(), [])
        self.email.assert_not_awaited()

    async def test_then_the_line_goes_on_in_order(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.od.busy = 40
        await self.run_line()

        self.od.busy = None
        await self.due_now()
        await self.run_line()

        self.assertEqual([a["AptDateTime"][11:16] for a in self.od.creates], ["09:00", "10:00"])
        self.assertEqual([(await self.reload(e)).processing_status for e in (john, mary)], ["processed", "processed"])

    async def test_a_paused_line_does_not_call_opendental_before_its_time(self):
        await self.event("John", "Ade", "09:00")
        self.od.busy = 40
        await self.run_line()
        self.od.busy = None
        searches = self.od.searches

        self.assertEqual((await self.run_line())["handled"], 0)
        self.assertEqual(self.od.searches, searches)

    async def test_how_long_it_waits(self):
        for asked, waits in ((True, 30), (1, 5), (600, 600), (10 ** 6, 3600)):
            with self.subTest(asked=asked):
                await self.event("John", "Ade", "09:00", appointment=f"john-{asked}")
                self.od.busy = asked  # True: OpenDental did not say how long
                await self.run_line()
                clinic = await self.fresh_clinic()
                self.assertAlmostEqual((utc(clinic.sync_paused_until) - now()).total_seconds(), waits, delta=2)
                clinic.sync_paused_until = None
                await self.db.commit()

    async def test_a_longer_pause_already_set_is_kept(self):
        await self.event("John", "Ade", "09:00")
        clinic = await self.fresh_clinic()
        later = now() + timedelta(minutes=10)
        clinic.sync_paused_until = later
        await self.db.commit()
        john = await self.db.scalar(select(InboundEvent))
        clinic = await self.fresh_clinic()
        self.od.busy = 40
        await line._practice_busy(self.db, AppointmentSyncLogService(self.db), clinic, john, None,
                                  OpenDentalBusyError("busy", retry_after=40))
        self.assertEqual(utc((await self.fresh_clinic()).sync_paused_until), later)

    async def test_a_booking_it_turned_away_goes_out_next_time_and_once(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.busy_on_next_create = True
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "waiting")
        [operation] = (await self.db.scalars(select(ExternalOperation).where(
            ExternalOperation.action == "appointment_create"))).all()
        self.assertEqual(operation.failure_code, "not_sent:OpenDentalBusyError")  # nothing to check before sending again

        await self.due_now()
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        self.assertEqual(len(self.od.creates), 1)

    async def test_a_change_from_opendental_waits_the_same_way(self):
        from app.services.clinic_connections import PRACTICE
        practice = (await self.fresh_clinic()).connection(PRACTICE)
        practice.first_load_done_at = now() - timedelta(days=1)
        await self.db.commit()
        self.od.chairs[1].append({"AptNum": 700, "PatNum": 5, "AptDateTime": "2026-12-01 09:00:00",
                                  "Pattern": "XXXXXX", "AptStatus": "Scheduled", "DateTStamp": self.od.now()})
        row = InboundEvent(clinic_id=self.clinic.id, crm_type="ghl", origin="practice", event_id="practice:700",
                           payload=encrypt_json_secret({"table": "Appointment", "row": {
                               "AptNum": 700, "PatNum": 5, "Op": 1, "AptStatus": "Scheduled", "Pattern": "XXXXXX",
                               "AptDateTime": "2026-12-01 09:00:00", "ClinicNum": 1, "DateTStamp": self.od.now()}}),
                           processing_status="queued", received_at=now())
        self.db.add(row)
        await self.db.commit()
        self.od.busy = 40

        await self.run_line()

        row = await self.reload(row)
        self.assertEqual((row.processing_status, row.attempt_count), ("waiting", 0))
        clinic = await self.fresh_clinic()
        self.assertAlmostEqual((utc(clinic.sync_paused_until) - now()).total_seconds(), 40, delta=5)
        self.assertNotEqual(clinic.od_health_status, "unreachable")


class OurProblemTests(ClinicLineTestCase):
    async def test_our_failures_retry_five_times_then_go_to_the_dead_queue(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.break_last_names.add("Ade")
        seen, waits = [], []
        for _ in range(6):
            await self.run_line()
            john = await self.reload(john)
            seen.append((john.processing_status, john.attempt_count))
            if john.next_attempt_at:
                waits.append(round((utc(john.next_attempt_at) - now()).total_seconds() / 60))
            await self.due_now(john)
        self.assertEqual(seen, [("retrying", 1), ("retrying", 2), ("retrying", 3), ("retrying", 4), ("retrying", 5),
                                ("dead", 6)])
        self.assertEqual(waits, [1, 5, 30, 120, 360])  # 1 min, 5 min, 30 min, 2 h, 6 h
        [alert] = await self.alerts()  # our team hears once, when it reaches the dead queue
        self.assertEqual((alert.audience, alert.code), ("internal", "dead_queue"))
        self.assertIn("tools.sync_line replay", alert.message)
        self.email.assert_not_awaited()  # our problem: the clinic is not emailed ...
        self.assertEqual(await self.notifications(), [])  # ... or notified
        log = await self.sync_log(john)
        self.assertEqual((log.sync_status, log.reason),
                         (SyncStatus.FAILED, "Stopped after 5 retries; our team has been alerted"))

        await self.run_line()  # the dead queue is never resent on its own
        self.assertEqual((await self.reload(john)).processing_status, "dead")

        self.od.break_last_names.clear()  # we fixed the bug, then resend
        self.assertEqual(await line.replay_dead_events(self.db, by="Funmi", clinic_id=self.clinic.id), 1)
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        self.assertIsNotNone((await self.reload(alert)).resolved_at)

    async def test_a_retired_event_is_closed_and_never_sent(self):
        # f4a100000018 retired the events older code saved under GoHighLevel's old name (owner, 2026-12-10).
        old = await self.event("John", "Ade", "09:00", appointment="john")
        old.processing_status = line.RETIRED
        await self.db.commit()
        await self.run_line()
        self.assertEqual((await self.reload(old)).processing_status, "retired")
        self.assertEqual(self.od.creates, [])
        from app.services import crm_appointment_service
        self.assertEqual(set(crm_appointment_service._CLOSED), set(line.DONE))  # closed in both places

        later = await self.event("John", "Ade", "11:00", appointment="john")  # not held behind it
        await self.run_line()
        self.assertEqual((await self.reload(later)).processing_status, "processed")
        self.assertEqual([a["AptDateTime"][11:16] for a in self.od.creates], ["11:00"])

    async def test_a_quick_retry_waits_one_minute_first(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.break_last_names.add("Ade")
        await self.run_line()
        john = await self.reload(john)
        self.assertAlmostEqual((utc(john.next_attempt_at) - now()).total_seconds(), 60, delta=5)
        self.wake.assert_awaited_once_with(self.clinic.id, at=utc(john.next_attempt_at))

    async def test_a_later_change_goes_through_and_replaces_the_one_still_retrying(self):
        booked = await self.event("John", "Ade", "09:00", appointment="john")
        await self.event("Mary", "Bello", "10:00")
        self.od.break_last_names.add("Ade")
        await self.run_line()
        self.assertEqual((await self.reload(booked)).processing_status, "retrying")

        self.od.break_last_names.clear()
        moved = await self.event("John", "Ade", "11:00", appointment="john")  # not held for hours
        await self.run_line()

        self.assertEqual((await self.reload(moved)).processing_status, "processed")
        self.assertEqual((await self.reload(booked)).processing_status, "superseded")
        self.assertEqual([a["AptDateTime"][11:16] for a in self.od.creates], ["10:00", "11:00"])


class UnreadableAnswerTests(ClinicLineTestCase):
    """OpenDental answers a read with something that is not a list of records. It is never read
    as "nothing there": that would show a taken chair as free, or add a patient who exists."""

    async def run_and_reload(self, event):
        with self.assertLogs("app.services.clinic_line", "ERROR"):
            await self.run_line()
        return await self.reload(event)

    async def test_a_chair_answer_that_is_not_a_list_books_nothing(self):
        self.od.sends_null.add("chairs")
        john = await self.run_and_reload(await self.event("John", "Ade", "09:00"))
        self.assertEqual((john.processing_status, self.od.creates), ("retrying", []))  # our side: retried
        self.assertIn("not a list", john.failure_reason)

    async def test_a_patient_search_answer_that_is_not_a_list_adds_nobody(self):
        self.od.sends_null.add("patients")
        john = await self.run_and_reload(await self.event("John", "Ade", "09:00"))
        self.assertEqual((john.processing_status, self.od.patients), ("retrying", {}))


class ClinicProblemTests(ClinicLineTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = await self.user("manager", RoleType.MANAGER)
        self.staff = await self.user("staff", RoleType.STAFF)

    async def test_a_clinic_problem_emails_the_manager_and_notifies_the_whole_team_once(self):
        first = await self.event("John", "Ade", "09:00", calendar="unmapped")
        second = await self.event("Mary", "Bello", "10:00", calendar="unmapped")
        # Read ids first: the worker's rollback expires every row in this shared session.
        team = sorted([self.owner.id, self.manager.id, self.staff.id])

        await self.run_line()

        for event in (first, second):
            event = await self.reload(event)
            self.assertEqual((event.processing_status, event.attempt_count), ("needs_attention", 1))
            self.assertAlmostEqual((utc(event.next_attempt_at) - now()).total_seconds(), 60, delta=5)
        [alert] = await self.alerts()  # two events, one problem, one alert
        self.assertEqual((alert.audience, alert.code), ("clinic", "chair_mapping"))
        self.assertIn("No chair is mapped to CRM calendar unmapped", alert.message)
        self.email.assert_awaited_once()
        self.assertEqual(self.email.await_args.kwargs["to"], "manager@clinic.example")
        self.assertIn("Sunrise", self.email.await_args.kwargs["subject"])
        self.assertNotIn("John", self.email.await_args.kwargs["body"])  # never patient details
        self.assertEqual(sorted(n.user_id for n in await self.notifications()), team)  # everyone on the team
        log = await self.sync_log(first)
        self.assertEqual((log.sync_status, log.failure_source), (SyncStatus.RETRYING, SyncFailureSource.CUSTOMER_CONFIGURATION))
        self.assertTrue(log.reason.startswith("Needs the clinic: No chair is mapped"))
        self.assertTrue(log.reason.endswith("(5 retries left)"))

        await self.due_now(first, second)
        await self.run_line()  # still not fixed: tried again, nobody told twice
        self.email.assert_awaited_once()
        self.assertEqual(len(await self.notifications()), 3)

    async def test_the_alert_closes_and_the_changes_go_through_once_it_is_fixed(self):
        john = await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "unmapped", "operatories": [1]}]}
        await self.db.commit()

        await self.due_now(john)
        await self.run_line()

        self.assertEqual((await self.reload(john)).processing_status, "processed")
        [alert] = await self.alerts()
        self.assertIsNotNone(alert.resolved_at)

    async def test_a_request_opendental_refuses_needs_the_clinic_at_once(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.refuse_last_names.add("Ade")
        await self.run_line()
        john = await self.reload(john)
        self.assertEqual((john.processing_status, john.attempt_count), ("needs_attention", 1))
        [alert] = await self.alerts()
        self.assertEqual(alert.code, "practice_refused")

    async def test_rejected_keys_pause_the_line_alert_once_and_use_no_retries(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.od.keys_rejected = True

        await self.run_line()

        john, mary = await self.reload(john), await self.reload(mary)
        self.assertEqual((john.processing_status, john.attempt_count), ("waiting", 0))  # no retry used
        self.assertEqual(mary.processing_status, "queued")  # the whole line waits: same keys for everyone
        clinic = await self.fresh_clinic()
        self.assertEqual((clinic.od_health_status, clinic.practice_key_checks), ("auth_failed", 0))
        self.assertAlmostEqual((utc(clinic.sync_paused_until) - now()).total_seconds(), 600, delta=5)
        [alert] = await self.alerts()
        self.assertEqual((alert.code, alert.subject_key), ("practice_credentials", "clinic"))
        self.assertIn("every 10 minutes, 5 times", alert.message)
        self.email.assert_awaited_once()
        log = await self.sync_log(john)
        self.assertEqual(log.sync_status, SyncStatus.QUEUED)
        self.assertTrue(log.reason.startswith("Needs the clinic: OpenDental rejected the clinic's API keys"))

    async def test_keys_are_checked_every_ten_minutes_five_times_then_the_line_waits_for_new_ones(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.keys_rejected = True
        await self.run_line()  # rejected: the clinic is alerted
        checks, gaps = [], []
        for _ in range(5):
            await self.due_now()  # ten minutes pass
            await self.run_line()  # one check
            clinic = await self.fresh_clinic()
            checks.append(clinic.practice_key_checks)
            if clinic.sync_paused_until:
                gaps.append(round((utc(clinic.sync_paused_until) - now()).total_seconds() / 60))

        self.assertEqual(checks, [1, 2, 3, 4, 5])
        self.assertEqual(gaps, [10, 10, 10, 10])  # after the fifth, no next check
        self.assertEqual(self.od.searches, 6)  # the first try and five checks
        self.assertIsNone(clinic.sync_paused_until)
        self.assertEqual((await self.reload(john)).attempt_count, 0)  # still all its retries
        [alert] = await self.alerts()
        self.assertIn("We have stopped trying", alert.message)
        self.email.assert_awaited_once()  # told once, not six times

        await self.due_now()
        self.assertEqual((await self.run_line())["handled"], 0)  # nothing more until new keys
        self.assertEqual(self.od.searches, 6)
        self.assertEqual(await line.wake_waiting_clinics(self.db), [])  # not even the cron

    async def test_new_keys_resume_the_line_at_once_in_order(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.od.keys_rejected = True
        await self.run_line()
        for _ in range(5):
            await self.due_now()
            await self.run_line()

        self.od.keys_rejected = False  # the clinic saved new keys
        self.assertTrue(await line.resume_after_new_keys(self.db, self.clinic.id, by=support("Funmi")))
        self.wake.assert_awaited_with(self.clinic.id)  # the doorbell rings straight away
        await self.run_line()

        self.assertEqual([(await self.reload(e)).processing_status for e in (john, mary)], ["processed", "processed"])
        self.assertEqual([a["AptDateTime"][11:16] for a in self.od.creates], ["09:00", "10:00"])
        clinic = await self.fresh_clinic()
        self.assertEqual((clinic.od_health_status, clinic.practice_key_checks, clinic.sync_paused_until), ("ok", 0, None))
        [alert] = await self.alerts()
        self.assertIsNotNone(alert.resolved_at)
        from app.models.entities import Audit_logs
        [audit] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "practice_keys_resumed"))).all()
        self.assertEqual((audit.entity_id, audit.clinic_id, audit.shown, audit.actor_name),
                         (str(self.clinic.id), self.clinic.id, True, "FumiSync support"))

    async def test_a_check_that_works_lets_everything_through(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.keys_rejected = True
        await self.run_line()
        await self.due_now()
        await self.run_line()  # first check fails
        self.od.keys_rejected = False  # fixed between checks (e.g. in OpenDental itself)
        await self.due_now()
        await self.run_line()  # second check works

        self.assertEqual((await self.reload(john)).processing_status, "processed")
        clinic = await self.fresh_clinic()
        self.assertEqual((clinic.od_health_status, clinic.practice_key_checks), ("ok", 0))

    async def test_a_clinic_problem_reaches_the_dead_queue_but_its_alert_stays_open(self):
        john = await self.event("John", "Ade", "09:00", calendar="unmapped")
        for _ in range(6):
            await self.run_line()
            await self.due_now(await self.reload(john))
        john = await self.reload(john)
        self.assertEqual((john.processing_status, john.attempt_count), ("dead", 6))
        by_code = {alert.code: alert for alert in await self.alerts()}
        self.assertIsNone(by_code["chair_mapping"].resolved_at)  # nothing went through: still open
        self.assertEqual(by_code["dead_queue"].audience, "internal")  # and our team knows it stopped
        self.email.assert_awaited_once()  # the manager was told at the first failure, not six times
        log = await self.sync_log(john)
        self.assertEqual(log.sync_status, SyncStatus.FAILED)
        self.assertTrue(log.reason.startswith("Stopped after 5 retries. Needs the clinic: No chair is mapped"))

        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "unmapped", "operatories": [1]}]}
        await self.db.commit()
        await line.replay_dead_events(self.db, by="Funmi", event_id=john.id)
        self.assertIsNotNone((await self.reload(by_code["dead_queue"])).resolved_at)  # queue empty again
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        self.assertIsNotNone((await self.reload(by_code["chair_mapping"])).resolved_at)

    async def test_once_the_cause_is_fixed_the_clinic_alert_closes_and_only_our_dead_queue_alert_remains(self):
        john = await self.event("John", "Ade", "09:00", calendar="unmapped")
        mary = await self.event("Mary", "Bello", "10:00", calendar="unmapped")
        await self.run_line()  # one shared chair-mapping alert
        john = await self.reload(john)
        john.processing_status, john.attempt_count = "dead", 6  # John's retries ran out earlier
        await self.db.commit()
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "unmapped", "operatories": [1]}]}
        await self.db.commit()

        await self.due_now(await self.reload(mary))
        await self.run_line()  # Mary goes through: the mapping is fixed

        self.assertEqual((await self.reload(mary)).processing_status, "processed")
        [mapping] = [a for a in await self.alerts() if a.code == "chair_mapping"]
        self.assertIsNotNone(mapping.resolved_at)  # the clinic is not told to fix what it fixed
        self.assertEqual((await self.reload(john)).processing_status, "dead")  # resending John is our job

    async def test_an_unclear_booking_waits_for_a_person_and_holds_that_appointments_later_changes(self):
        john = await self.event("John", "Ade", "09:00", appointment="john")
        self.od.lose_reply_to_next_create = True
        await self.run_line()  # the create timed out ...
        self.od.chairs[1].append({**self.od.creates[0], "AptNum": 777})  # ... and OpenDental shows two matches
        moved = await self.event("John", "Ade", "11:00", appointment="john")
        await self.due_now(await self.reload(john))

        await self.run_line()

        john = await self.reload(john)
        self.assertEqual((john.processing_status, john.attempt_count), ("waiting", 1))
        self.assertEqual((await self.reload(moved)).processing_status, "queued")  # a create may exist: wait
        [alert] = [a for a in await self.alerts() if a.code == "outcome_unclear"]
        self.assertEqual(alert.audience, "internal")
        self.assertEqual(len(self.od.creates), 1)  # never booked twice

    async def test_a_booking_on_opendentals_second_page_still_takes_the_chair(self):
        self.od.fill_a_page(1)
        self.od.occupy(1, "09:00")  # on the second page
        john = await self.event("John", "Ade", "09:00")
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        [booked] = self.od.creates
        self.assertIn(booked, self.od.chairs[2])  # chair 1 is taken at 09:00

    async def test_a_chairs_day_that_cannot_be_read_in_full_is_never_taken_as_free(self):
        self.od.fill_a_page(1)
        self.od.occupy(1, "09:00")
        self.od.ignores_offset = True  # the second page never comes
        john = await self.event("John", "Ade", "09:00")
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "needs_attention")
        self.assertEqual(self.od.creates, [])  # not booked from part of the day
        [alert] = await self.alerts()
        self.assertEqual((alert.audience, alert.code), ("clinic", "schedule_incomplete"))
        self.assertIn("chair 1 on 2026-12-01", alert.message)

    async def test_a_newer_change_goes_through_and_replaces_the_one_that_needed_attention(self):
        self.od.occupy(1, "09:00")
        self.od.occupy(2, "09:00")
        booked = await self.event("John", "Ade", "09:00", appointment="john")  # no chair free at 09:00
        await self.run_line()
        self.assertEqual((await self.reload(booked)).processing_status, "needs_attention")

        moved = await self.event("John", "Ade", "11:00", appointment="john")  # John moves to 11:00
        await self.run_line()

        self.assertEqual((await self.reload(moved)).processing_status, "processed")
        booked = await self.reload(booked)
        self.assertEqual(booked.processing_status, "superseded")
        self.assertEqual((await self.sync_log(booked)).is_billable, False)
        [alert] = await self.alerts()
        self.assertIsNotNone(alert.resolved_at)

    async def test_an_email_that_fails_is_tried_again_and_never_stops_the_line(self):
        self.email.side_effect = ConnectionError("smtp down")
        john = await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()
        [alert] = await self.alerts()
        self.assertEqual((alert.emailed_at, alert.email_error), (None, "smtp down"))
        self.assertEqual((await self.reload(john)).processing_status, "needs_attention")

        self.email.side_effect = None
        await self.due_now(john)
        await self.run_line()
        self.assertIsNotNone((await self.reload(alert)).emailed_at)

    async def test_without_email_settings_the_team_is_still_notified(self):
        from app.infrastructure.email import send_email
        with patch.object(alert_emails, "send_email", send_email):  # the real one, SMTP not configured
            await self.event("John", "Ade", "09:00", calendar="unmapped")
            await self.run_line()
        [alert] = await self.alerts()
        self.assertIsNone(alert.emailed_at)
        self.assertIn("Email is not set up", alert.email_error)
        self.assertEqual(len(await self.notifications()), 3)

    async def test_with_no_manager_the_admin_then_the_owner_is_emailed(self):
        clinic = await self.fresh_clinic()
        self.assertEqual([u.email for u in await sync_alerts.clinic_managers(self.db, clinic)], ["manager@clinic.example"])
        for assignment in (await self.db.scalars(select(RoleAssignment))).all():
            assignment.is_active = False
        await self.db.commit()
        self.assertEqual([u.email for u in await sync_alerts.clinic_managers(self.db, clinic)], ["owner@clinic.example"])
        await self.user("admin", RoleType.ADMIN)
        self.assertEqual([u.email for u in await sync_alerts.clinic_managers(self.db, clinic)], ["admin@clinic.example"])

    async def test_the_clinic_list_shows_what_needs_fixing(self):
        from app.services.dso_clinic_page_service import clinic_attention_reason
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()
        clinic = await self.fresh_clinic()
        found = await sync_alerts.open_clinic_alerts(self.db, [clinic.id])
        with patch("app.services.dso_clinic_page_service.has_invalid_clinic_config", return_value=False):
            reason = clinic_attention_reason(clinic, now(), found.get(clinic.id))
            self.assertTrue(reason.startswith("No chair is mapped to CRM calendar unmapped"))
            self.assertEqual(clinic_attention_reason(clinic, now(), (3, "Oldest problem")),
                             "3 problems are holding CRM changes back. Oldest: Oldest problem")


class InterruptedSaveTests(ClinicLineTestCase):
    """The worker stops just before an event's sync log is written. The event and its log are
    saved in one commit, so the next worker finds the event unfinished and takes both to the end;
    a finished event whose log never caught up would be left so for good."""

    async def worker_stops_before(self, log_write):
        with patch.object(AppointmentSyncLogService, log_write, side_effect=SystemExit("worker stopped")), \
                self.assertRaises(SystemExit):
            await self.run_line()
        await self.db.rollback()  # what the stopped worker had not saved is gone
        await self.db.refresh(self.clinic)

    async def test_a_booking_that_went_through_ends_with_its_log_saying_so(self):
        john = await self.event("John", "Ade", "09:00")
        await self.worker_stops_before("mark_success")
        self.assertEqual((await self.reload(john)).processing_status, "processing")  # unfinished: picked again
        await self.run_line()
        log = await self.sync_log(john)
        self.assertEqual(((await self.reload(john)).processing_status, log.sync_status, log.counts_toward_usage),
                         ("processed", SyncStatus.PROCESSED, True))
        self.assertEqual(len(self.od.creates), 1)

    async def test_an_event_with_no_sync_log_is_saved_too(self):
        john = await self.event("John", "Ade", "09:00")
        sync_log = await self.sync_log(john)
        john.sync_log_id = None  # saved before events pointed at their log
        await self.db.delete(sync_log)
        await self.db.commit()
        # The worker stops right after the event is saved, before the follow-ups that commit too.
        with patch.object(line, "_after_success", side_effect=SystemExit("worker stopped")), \
                self.assertRaises(SystemExit):
            await self.run_line()
        await self.db.rollback()  # only what was committed counts
        self.assertEqual((await self.reload(john)).processing_status, "processed")

    async def test_an_older_change_a_newer_one_replaced_ends_with_its_log_saying_so(self):
        self.od.occupy(1, "09:00")
        self.od.occupy(2, "09:00")
        booked = await self.event("John", "Ade", "09:00", appointment="john")  # no chair free: needs attention
        await self.run_line()
        await self.event("John", "Ade", "11:00", appointment="john")
        await self.worker_stops_before("mark_superseded")  # the newer one went through; closing the older one
        await self.due_now(await self.reload(booked))
        await self.run_line()
        log = await self.sync_log(booked)
        self.assertEqual(((await self.reload(booked)).processing_status, log.sync_status, log.operation, log.is_billable),
                         ("superseded", SyncStatus.PROCESSED, "superseded", False))

    async def test_an_event_moved_to_the_dead_queue_ends_with_its_log_and_alert_saying_so(self):
        john = await self.event("John", "Ade", "09:00")
        john.attempt_count = 5  # its last retry
        await self.db.commit()
        self.od.break_last_names.add("Ade")  # fails on our side
        with self.assertLogs("app.services.clinic_line", "ERROR"):
            await self.worker_stops_before("mark_failure")
        with self.assertLogs("app.services.clinic_line", "ERROR"):
            await self.run_line()
        log = await self.sync_log(john)
        self.assertEqual(((await self.reload(john)).processing_status, log.sync_status), ("dead", SyncStatus.FAILED))
        self.assertIn(sync_alerts.DEAD_QUEUE, [alert.code for alert in await self.alerts()])


class DeadQueueTests(ClinicLineTestCase):
    async def dead(self, *events):
        for event in events:
            event.processing_status, event.attempt_count = "dead", 6
        await self.db.commit()

    async def test_replay_needs_a_name_and_only_touches_dead_events(self):
        dead = await self.event("John", "Ade", "09:00")
        waiting = await self.event("Mary", "Bello", "10:00")
        await self.dead(dead)
        with self.assertRaises(ValueError):
            await line.replay_dead_events(self.db, by=" ", clinic_id=self.clinic.id)

        self.assertEqual(await line.replay_dead_events(self.db, by="Funmi", clinic_id=self.clinic.id), 1)

        dead, waiting = await self.reload(dead), await self.reload(waiting)
        self.assertEqual((dead.processing_status, dead.attempt_count), ("queued", 0))  # a fresh set of retries
        self.assertEqual(waiting.processing_status, "queued")
        from app.models.entities import Audit_logs
        [audit] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "replayed_from_dead_queue"))).all()
        self.assertEqual(audit.entity_id, str(dead.id))
        self.wake.assert_awaited_with(self.clinic.id)

    async def test_the_resend_is_logged_with_the_clinics_own_dental_system(self):
        from app.integrations.practice import registry
        from app.models.entities import Audit_logs
        dead = await self.event("John", "Ade", "09:00")
        await self.dead(dead)
        self.clinic.connection("practice").provider = "dentrix"
        await self.db.commit()
        dentrix = MagicMock()
        dentrix.name = "Dentrix"
        with patch.dict(registry._SYSTEMS, {"dentrix": dentrix}):
            await line.replay_dead_events(self.db, by="Funmi", clinic_id=self.clinic.id)
        [row] = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "changes_resent"))).all()
        self.assertEqual(row.summary, "Resent 1 failed change to Dentrix")

    async def test_a_resent_change_is_bulk_work_and_a_new_one_is_live(self):
        resent = await self.event("John", "Ade", "09:00")
        await self.dead(resent)
        await line.replay_dead_events(self.db, by="Funmi", clinic_id=self.clinic.id)
        self.assertIsNotNone((await self.reload(resent)).replayed_at)
        await self.event("Mary", "Bello", "10:00")

        await self.run_line()

        # The resent change goes first (it is older), but takes only turns no live change wants.
        self.assertEqual(self.od.priorities, [pacer.BULK, pacer.LIVE])
        self.assertEqual(pacer.priority(), pacer.LIVE)  # nothing after it is bulk by mistake

    async def test_a_newer_change_replaces_a_dead_one(self):
        dead = await self.event("John", "Ade", "09:00", appointment="john")
        await self.dead(dead)
        await self.event("John", "Ade", "11:00", appointment="john")
        await self.run_line()
        self.assertEqual((await self.reload(dead)).processing_status, "superseded")

    async def test_the_cron_wake_skips_disabled_clinics(self):
        await self.event("John", "Ade", "09:00")
        clinic = await self.fresh_clinic()
        clinic.is_disabled = True
        await self.db.commit()
        self.assertEqual(await line.wake_waiting_clinics(self.db), [])
        self.wake.assert_not_awaited()

        clinic.is_disabled = False
        await self.db.commit()
        self.assertEqual(await line.wake_waiting_clinics(self.db), [self.clinic.id])

    async def test_the_cron_wake_skips_work_that_is_not_due_yet(self):
        john = await self.event("John", "Ade", "09:00")
        john.next_attempt_at = now() + timedelta(hours=1)  # its next try is still to come
        await self.db.commit()
        self.assertEqual(await line.wake_waiting_clinics(self.db), [])

        john.next_attempt_at = None
        clinic = await self.fresh_clinic()
        clinic.sync_paused_until = now() + timedelta(minutes=5)  # the dental system is paused
        await self.db.commit()
        self.assertEqual(await line.wake_waiting_clinics(self.db), [])

        clinic.sync_paused_until = now() - timedelta(seconds=1)  # the pause is over: due again
        await self.db.commit()
        self.assertEqual(await line.wake_waiting_clinics(self.db), [self.clinic.id])
        self.wake.assert_awaited_once_with(self.clinic.id)

    async def test_the_cron_wake_skips_a_change_waiting_behind_an_earlier_one(self):
        """The sweep wakes a clinic only for an event its worker would take (review, 2026-12-17). A
        booking being checked again in a few minutes holds the next change to it: the sweep saw that
        second change as due, and woke a worker that found nothing to do, on every run."""
        first = await self.event("John", "Ade", "09:00", appointment="john")
        first.processing_status, first.next_attempt_at = "waiting", now() + timedelta(minutes=5)
        second = await self.event("John", "Ade", "11:00", appointment="john")
        await self.db.commit()
        clinic = await self.fresh_clinic()
        self.assertIsNone(await line.ready_event(self.db, clinic, now()))  # nothing its worker would take

        self.assertEqual(await line.wake_waiting_clinics(self.db), [])
        self.wake.assert_not_awaited()

        first.next_attempt_at = now() - timedelta(seconds=1)  # the wait is over: both move, in order
        await self.db.commit()
        self.assertEqual(await line.wake_waiting_clinics(self.db), [self.clinic.id])
        await self.run_line()
        self.assertEqual([(await self.reload(event)).processing_status for event in (first, second)],
                         ["processed", "processed"])

    async def test_the_cron_wake_still_rings_for_another_appointments_change(self):
        held = await self.event("John", "Ade", "09:00", appointment="john")
        held.processing_status, held.next_attempt_at = "waiting", now() + timedelta(minutes=5)
        await self.event("John", "Ade", "11:00", appointment="john")  # behind it
        await self.db.commit()
        self.assertEqual(await line.wake_waiting_clinics(self.db), [])
        mary = await self.event("Mary", "Bello", "10:00")  # nothing holds hers
        self.assertEqual(await line.wake_waiting_clinics(self.db), [self.clinic.id])
        await self.run_line()
        self.assertEqual((await self.reload(mary)).processing_status, "processed")

    async def test_the_sweep_and_the_worker_agree_on_every_kind_of_wait(self):
        """Whatever state the clinic's events are in, the sweep wakes it exactly when its worker
        would find an event to take."""
        at = now()
        for status in ("queued", "waiting", "retrying", "needs_attention", "processing", "processed", "dead"):
            for due in (None, at - timedelta(minutes=1), at + timedelta(minutes=5)):
                for later in ("queued", "retrying", None):
                    with self.subTest(status=status, due=due, later=later):
                        await self.db.execute(delete(InboundEvent))
                        rows = [(status, due, at - timedelta(minutes=30))]
                        if later:
                            rows.append((later, None, at - timedelta(minutes=20)))
                        for row_status, row_due, came in rows:  # two changes to one appointment
                            self.db.add(InboundEvent(
                                clinic_id=self.clinic.id, crm_type="ghl", event_id="john", payload=encrypt_json_secret({}),
                                processing_status=row_status, next_attempt_at=row_due, received_at=came))
                        await self.db.commit()
                        taken = await line.ready_event(self.db, await self.fresh_clinic(), now())
                        self.assertEqual(await line.wake_waiting_clinics(self.db),
                                         [self.clinic.id] if taken is not None else [])


class SameMomentTests(ClinicLineTestCase):
    """Two changes to one appointment that came at the same moment (a first load's appointments and
    rows replayed together are dated alike) go in the order of their ids. A change that goes
    through replaces only the ones before it in that order (review, 2026-12-17): it compared the
    times alone, so the later of the two, still waiting for its retry, was closed as replaced by
    the earlier one, and the newer change never reached the dental system."""

    async def two_at_one_moment(self):
        at = now() - timedelta(minutes=30)
        events = [await self.event("John", "Ade", start, appointment="john", received_at=at)
                  for start in ("09:00", "11:00")]
        return sorted(events, key=lambda event: event.id.hex)  # the line's order: the id decides

    async def test_the_earlier_going_through_leaves_the_later_one_to_its_retry(self):
        first, second = await self.two_at_one_moment()
        # Both failed once (an outage). The earlier one's retry is due; the later one's is not yet.
        first.processing_status, first.attempt_count, first.next_attempt_at = "retrying", 1, now() - timedelta(seconds=1)
        second.processing_status, second.attempt_count, second.next_attempt_at = "retrying", 1, now() + timedelta(hours=1)
        await self.db.commit()

        await self.run_line()

        self.assertEqual((await self.reload(first)).processing_status, "processed")
        self.assertEqual((await self.reload(second)).processing_status, "retrying")  # not replaced: it is newer
        self.assertNotEqual((await self.sync_log(second)).sync_status, SyncStatus.PROCESSED)

        await self.due_now(second)
        await self.run_line()
        self.assertEqual((await self.reload(second)).processing_status, "processed")  # and it reaches the system

    async def test_the_later_going_through_replaces_the_earlier_one(self):
        first, second = await self.two_at_one_moment()
        first.processing_status, first.attempt_count, first.next_attempt_at = "retrying", 1, now() + timedelta(hours=1)
        await self.db.commit()

        await self.run_line()

        self.assertEqual((await self.reload(second)).processing_status, "processed")
        self.assertEqual((await self.reload(first)).processing_status, "superseded")

    async def test_the_later_one_in_the_dead_queue_is_kept_too(self):
        first, second = await self.two_at_one_moment()
        second.processing_status, second.attempt_count = "dead", 6
        await self.db.commit()
        await self.run_line()
        self.assertEqual((await self.reload(first)).processing_status, "processed")
        self.assertEqual((await self.reload(second)).processing_status, "dead")

    async def test_the_two_go_in_the_order_the_line_holds_them_in(self):
        first, second = await self.two_at_one_moment()
        clinic = await self.fresh_clinic()
        self.assertEqual((await line.ready_event(self.db, clinic, now())).id, first.id)
        await self.run_line()
        self.assertEqual([(await self.reload(event)).processing_status for event in (first, second)],
                         ["processed", "processed"])


class StaffChangeTests(ClinicLineTestCase):
    """A CRM change reaches an appointment staff may have changed in OpenDental since we wrote it.
    FumiSync reads it there first: the newest change wins, and a completed visit is never changed.
    Events here arrived about 30 minutes ago; OpenDental's clock is the clinic's (UTC)."""

    async def booked(self):
        """John's appointment, booked by FumiSync at 09:00 in chair 1. Returns its AptNum."""
        await self.event("John", "Ade", "09:00", appointment="john")
        await self.run_line()
        [booked] = self.od.creates
        return booked["AptNum"]

    async def alert(self, code):
        [alert] = [alert for alert in await self.alerts() if alert.code == code]
        return alert

    async def test_a_resent_change_does_not_undo_a_move_staff_made_after_it(self):
        apt = await self.booked()
        late = await self.event("John", "Ade", "10:00", appointment="john")
        late.processing_status, late.attempt_count = "dead", 6  # it went to the dead queue
        await self.db.commit()
        self.od.move(apt, start="2026-12-01 11:00:00", ago=timedelta(minutes=5))  # staff moved it since

        await line.replay_dead_events(self.db, by="Funmi", event_id=late.id)
        await self.run_line()

        self.assertEqual(self.od.updates, [])  # OpenDental keeps 11:00
        self.assertEqual(self.od.find(apt)[1]["AptDateTime"], "2026-12-01 11:00:00")
        self.assertEqual((await self.reload(late)).processing_status, "needs_attention")
        alert = await self.alert("changed_in_practice")
        self.assertEqual(alert.audience, "clinic")
        for words in ("after the CRM change", "2026-12-01 11:00 to 11:30, Scheduled", "2026-12-01 10:00 to 10:30"):
            self.assertIn(words, alert.message)

        # The clinic makes OpenDental match the CRM: the next try finds the change there and finishes.
        self.od.move(apt, start="2026-12-01 10:00:00")
        await self.due_now(late)
        await self.run_line()
        self.assertEqual((await self.reload(late)).processing_status, "processed")
        self.assertEqual(self.od.updates, [])
        self.assertIsNotNone((await self.alert("changed_in_practice")).resolved_at)

    async def test_a_crm_change_newer_than_staffs_goes_through(self):
        apt = await self.booked()
        self.od.move(apt, start="2026-12-01 11:00:00", ago=timedelta(hours=1))  # before the CRM change arrived
        change = await self.event("John", "Ade", "10:00", appointment="john")
        await self.run_line()
        [(moved, sent)] = self.od.updates
        self.assertEqual((moved, sent.AptDateTime), (apt, "2026-12-01 10:00:00"))
        self.assertEqual((await self.reload(change)).processing_status, "processed")

    async def test_a_completed_visit_is_never_changed(self):
        apt = await self.booked()
        self.od.move(apt, status="Complete", ago=timedelta(hours=2))  # even long before the CRM change
        change = await self.event("John", "Ade", "10:00", appointment="john")
        await self.run_line()
        self.assertEqual(self.od.updates, [])
        self.assertEqual(self.od.find(apt)[1]["AptStatus"], "Complete")
        self.assertEqual((await self.reload(change)).processing_status, "needs_attention")
        self.assertIn("never changes a completed visit", (await self.alert("visit_completed")).message)

    async def test_changes_too_close_together_to_order_are_left_for_a_person(self):
        apt = await self.booked()
        change = await self.event("John", "Ade", "10:00", appointment="john", received_at=now() - timedelta(minutes=10))
        self.od.move(apt, start="2026-12-01 11:00:00", ago=timedelta(minutes=10, seconds=30))  # 30 s before it
        await self.run_line()
        self.assertEqual(self.od.updates, [])
        self.assertEqual((await self.reload(change)).processing_status, "needs_attention")
        self.assertIn("cannot tell which is newer", (await self.alert("changed_in_practice")).message)

    async def test_a_change_opendental_already_shows_sends_nothing(self):
        # Staff made the same move by hand; it is also how an echo of our own change ends.
        apt = await self.booked()
        self.od.move(apt, start="2026-12-01 10:00:00", chair=2, ago=timedelta(minutes=5))
        change = await self.event("John", "Ade", "10:00", appointment="john")
        await self.run_line()
        self.assertEqual(self.od.updates, [])
        self.assertEqual((await self.reload(change)).processing_status, "processed")
        row = await self.db.scalar(select(Appointments).filter_by(event_id="john").execution_options(populate_existing=True))
        self.assertEqual(row.start_time, "2026-12-01 10:00:00")  # what OpenDental now holds

    async def test_a_moved_appointment_keeps_the_chair_staff_gave_it_when_free(self):
        apt = await self.booked()
        self.od.move(apt, chair=2, ago=timedelta(hours=1))  # same time, another chair
        await self.event("John", "Ade", "10:00", appointment="john")
        await self.run_line()
        [(moved, sent)] = self.od.updates
        self.assertEqual((sent.AptDateTime, sent.Op), ("2026-12-01 10:00:00", "2"))  # chair 1 is free too

    async def test_an_appointment_deleted_in_opendental_is_not_booked_again_on_its_own(self):
        apt = await self.booked()
        patient = self.od.creates[0]["PatNum"]
        self.od.delete(apt)
        change = await self.event("John", "Ade", "10:00", appointment="john")
        await self.run_line()
        self.assertEqual((len(self.od.creates), self.od.updates), (1, []))
        self.assertEqual((await self.reload(change)).processing_status, "needs_attention")
        self.assertIn("deleted in OpenDental", (await self.alert("appointment_gone")).message)

        # Staff book the visit again at the CRM's time: the next try links to it.
        self.od.chairs[2].append({"AptNum": 900, "PatNum": patient, "AptDateTime": "2026-12-01 10:00:00",
                                  "Pattern": "XXXXXX", "AptStatus": "Scheduled"})
        await self.due_now(change)
        await self.run_line()
        self.assertEqual((await self.reload(change)).processing_status, "processed")
        self.assertEqual((len(self.od.creates), self.od.updates), (1, []))
        row = await self.db.scalar(select(Appointments).filter_by(event_id="john").execution_options(populate_existing=True))
        self.assertEqual(row.AptNum, 900)

    async def test_a_visit_staff_already_booked_is_linked_not_booked_twice(self):
        self.od.patients[101] = {"PatNum": 101, "FName": "John", "LName": "Ade", "Birthdate": "1990-01-01"}
        self.od.chairs[2].append({"AptNum": 700, "PatNum": 101, "AptDateTime": "2026-12-01 09:00:00",
                                  "Pattern": "XXXXXX", "AptStatus": "Scheduled", "Note": "Staff's note"})
        john = await self.event("John", "Ade", "09:00", appointment="john", note="From the CRM")
        await self.run_line()
        self.assertEqual((self.od.creates, self.od.notes), ([], []))  # staff's note is kept
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        row = await self.db.scalar(select(Appointments).filter_by(event_id="john"))
        self.assertEqual(row.AptNum, 700)

        # A second CRM appointment at the same time is another visit: 700 is already the first one's.
        await self.event("John", "Ade", "09:00", appointment="john-again")
        await self.run_line()
        self.assertEqual(len(self.od.creates), 1)



class DashboardFactsTests(ClinicLineTestCase):
    async def test_a_crm_booking_is_marketings_and_a_patient_fumisync_added_is_a_first_visit(self):
        # The Overview (owner, 2026-12-15): who booked it, when it arrived, a first visit.
        self.od.patients[500] = {"PatNum": 500, "FName": "Mary", "LName": "Bello", "Birthdate": "1990-01-01"}
        john = await self.event("John", "Ade", "09:00", appointment="john")  # not in OpenDental: FumiSync adds him
        mary = await self.event("Mary", "Bello", "11:00", appointment="mary")  # already a patient
        await self.run_line()
        rows = {row.event_id: row for row in (await self.db.scalars(select(Appointments))).all()}
        self.assertEqual((rows["john"].booked_by, rows["john"].new_patient, rows["john"].times_moved), ("crm", True, 0))
        self.assertEqual((rows["mary"].booked_by, rows["mary"].new_patient, rows["mary"].times_moved), ("crm", None, 0))
        for event, row in ((john, rows["john"]), (mary, rows["mary"])):
            self.assertEqual(row.booked_at.replace(tzinfo=None), event.received_at.replace(tzinfo=None))


class CrmClockTests(ClinicLineTestCase):
    """The CRM writes each change's times on its location's clock, and we read them on the
    clinic's. Registration checks the two agree; the line asks again before it sends anything,
    because the location's timezone can be changed later, in the CRM. The clinic here is on UTC."""

    def crm_says(self, answer):
        self.crm_timezone.side_effect = answer if isinstance(answer, Exception) else (lambda **_: answer)

    async def test_a_crm_on_another_clock_holds_the_line_and_alerts_the_clinic_once(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.crm_says("Africa/Lagos")  # changed in the CRM: its 09:00 is 08:00 here, an hour off

        await self.run_line()

        self.assertEqual(self.od.creates, [])  # nothing booked at the wrong time
        self.crm_timezone.assert_awaited_with(api_key="key", account_ref="location")  # the clinic's own CRM
        john, mary = await self.reload(john), await self.reload(mary)
        self.assertEqual((john.processing_status, john.attempt_count), ("waiting", 0))  # no retry used
        self.assertEqual(mary.processing_status, "queued")  # the whole line waits: one clock for all
        clinic = await self.fresh_clinic()
        self.assertAlmostEqual((utc(clinic.sync_paused_until) - now()).total_seconds(), 600, delta=5)
        [alert] = await self.alerts()
        self.assertEqual((alert.audience, alert.code, alert.subject_key), ("clinic", "crm_timezone", "clinic"))
        self.assertIn("GoHighLevel keeps this location's appointment times in Africa/Lagos", alert.message)
        self.assertIn("set the location's timezone back to UTC", alert.message)
        self.email.assert_awaited_once()
        log = await self.sync_log(john)
        self.assertTrue(log.reason.startswith("Needs the clinic: GoHighLevel keeps"))

        for _ in range(3):  # asked again every 10 minutes, for as long as it takes
            await self.due_now()
            await self.run_line()
        self.assertEqual((self.od.creates, self.crm_timezone.await_count), ([], 4))
        self.assertEqual((await self.reload(john)).attempt_count, 0)
        self.email.assert_awaited_once()  # told once

    async def test_once_the_crm_is_set_right_the_held_changes_go_through_in_order(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        self.crm_says("Africa/Lagos")
        await self.run_line()

        self.crm_says("Etc/UTC")  # set back in the CRM: another name for the clinic's clock
        await self.due_now()
        await self.run_line()

        self.assertEqual([(await self.reload(e)).processing_status for e in (john, mary)], ["processed", "processed"])
        self.assertEqual([a["AptDateTime"][11:16] for a in self.od.creates], ["09:00", "10:00"])
        [alert] = await self.alerts()
        self.assertIsNotNone(alert.resolved_at)

    async def test_the_clock_alert_closes_once_the_crm_agrees_whatever_the_change_meets_next(self):
        john = await self.event("John", "Ade", "09:00", calendar="unmapped")
        self.crm_says("Africa/Lagos")
        await self.run_line()
        self.crm_says("UTC")
        await self.due_now()
        await self.run_line()  # the clock is right now; the change meets another problem

        alerts = {alert.code: alert for alert in await self.alerts()}
        self.assertIsNotNone(alerts["crm_timezone"].resolved_at)
        self.assertIsNone(alerts["chair_mapping"].resolved_at)
        self.assertEqual((await self.reload(john)).processing_status, "needs_attention")

    async def test_when_the_crm_cannot_say_its_last_answer_stands(self):
        john = await self.event("John", "Ade", "09:00")
        self.crm_says(GhlUnavailableError("slow"))  # nothing known against the clinic's clock: it goes
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")

        mary = await self.event("Mary", "Bello", "10:00")
        self.crm_says("Africa/Lagos")
        await self.run_line()
        for answer in (GhlUnavailableError("slow"), None, "Not/A_Zone"):  # known to differ: still held
            with self.subTest(answer=repr(answer)):
                self.crm_says(answer)
                await self.due_now()
                await self.run_line()
                self.assertEqual((await self.reload(mary)).processing_status, "waiting")
        self.assertEqual(len(self.od.creates), 1)
        [alert] = await self.alerts()
        self.assertIsNone(alert.resolved_at)

    async def test_the_crm_is_asked_once_a_turn_and_only_with_something_to_send(self):
        await self.run_line()
        self.crm_timezone.assert_not_awaited()
        for last_name, start in (("Ade", "09:00"), ("Bello", "10:00"), ("Cole", "11:00")):
            await self.event("Ann", last_name, start)
        in_transaction = []
        self.crm_timezone.side_effect = lambda **_: in_transaction.append(self.db.in_transaction()) or "UTC"
        await self.run_line()
        self.assertEqual((len(self.od.creates), self.crm_timezone.await_count), (3, 1))
        self.assertEqual(in_transaction, [False])  # no database transaction waits on the CRM


class AlertEmailTests(ClinicLineTestCase):
    """Each manager's email is its own row (alert_emails), saved with the alert and sent by its
    own job. One person's failed delivery is tried again without emailing the others twice,
    and the clinic's line never waits on the email server. Ada and Bola manage the clinic."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ada = await self.user("ada", RoleType.MANAGER)
        self.bola = await self.user("bola", RoleType.MANAGER)

    def emailed(self):
        return sorted(call.kwargs["to"].split("@")[0] for call in self.email.await_args_list)

    async def email_row(self, user):
        return await self.db.scalar(select(AlertEmail).where(AlertEmail.user_id == user.id)
                                    .execution_options(populate_existing=True))

    async def minutes_to_next_try(self, user):
        row = await self.email_row(user)
        return None if row.next_attempt_at is None else round((utc(row.next_attempt_at) - now()).total_seconds() / 60)

    async def test_a_manager_whose_email_failed_is_tried_again_and_nobody_else_is(self):
        def deliver(*, to, subject, body):
            if to.startswith("bola@"):
                raise ConnectionError("mailbox unavailable")
        self.email.side_effect = deliver
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()
        self.assertEqual(self.emailed(), ["ada", "bola"])
        [alert] = await self.alerts()
        self.assertEqual((alert.emailed_at, alert.email_error), (None, "mailbox unavailable"))  # not everyone has it

        self.email.side_effect = None
        await self.due_now()
        await self.run_line()  # the event is tried again too, and still needs the clinic

        self.assertEqual(self.emailed(), ["ada", "bola", "bola"])  # Bola again; Ada had it
        alert = await self.reload(alert)
        self.assertEqual((alert.emailed_at is not None, alert.email_error), (True, None))

    async def test_the_line_saves_the_emails_and_never_sends_them_itself(self):
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await worker.work_through_clinic(self.clinic.id)  # the line alone
        self.email.assert_not_awaited()
        self.ring_emails.assert_awaited_once()  # it rings the email job
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(AlertEmail)), 2)

        await worker.send_alert_emails()  # the email job
        self.assertEqual(self.emailed(), ["ada", "bola"])

    async def test_tries_spread_out_then_stop_and_our_team_hears(self):
        self.email.side_effect = ConnectionError("smtp down")
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()  # the first try
        gaps = []
        for retry in range(5):
            gaps.append(await self.minutes_to_next_try(self.ada))
            await self.emails_due()
            if retry < 4:
                await worker.send_alert_emails()
            else:
                with self.assertLogs("app.services.alert_emails", "ERROR"):
                    await worker.send_alert_emails()

        self.assertEqual(gaps, [5, 30, 120, 360, 720])
        row = await self.email_row(self.ada)
        self.assertEqual((row.attempts, row.next_attempt_at, row.sent_at, row.last_error), (6, None, None, "smtp down"))
        await self.emails_due()
        await worker.send_alert_emails()
        self.assertEqual(self.emailed().count("ada"), 6)  # given up: no seventh try

    async def test_without_email_settings_no_try_is_used_and_it_goes_once_they_are_set(self):
        from app.infrastructure.email import send_email
        with patch.object(alert_emails, "send_email", send_email):  # the real one, SMTP not configured
            await self.event("John", "Ade", "09:00", calendar="unmapped")
            await self.run_line()
        row = await self.email_row(self.ada)
        self.assertEqual((row.attempts, await self.minutes_to_next_try(self.ada)), (0, 60))
        [alert] = await self.alerts()
        self.assertIn("Email is not set up", alert.email_error)

        await self.emails_due()  # email is set up now
        await worker.send_alert_emails()
        self.assertEqual(self.emailed(), ["ada", "bola"])

    async def test_switched_off_alert_emails_are_kept_unsent_until_switched_on(self):
        # Owner, 2026-12-08: no live alerts for now. Email is set up for sign-up codes, but no
        # manager is emailed about an alert; the in-app alerts still show.
        from app.config import settings
        with patch.object(settings, "alert_emails_enabled", False):
            await self.event("John", "Ade", "09:00", calendar="unmapped")
            await self.run_line()
        self.email.assert_not_awaited()
        row = await self.email_row(self.ada)
        self.assertEqual((row.attempts, row.last_error), (0, alert_emails.SWITCHED_OFF))
        self.assertEqual(len(await self.notifications()), 3)
        await self.emails_due()  # switched on (the tests' setting)
        await worker.send_alert_emails()
        self.assertEqual(self.emailed(), ["ada", "bola"])

    async def test_nothing_is_emailed_about_a_problem_already_fixed(self):
        self.email.side_effect = ConnectionError("smtp down")
        john = await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "unmapped", "operatories": [1]}]}
        await self.db.commit()
        await self.due_now(john)
        await worker.work_through_clinic(self.clinic.id)  # fixed: the alert closes
        [alert] = await self.alerts()
        self.assertIsNotNone(alert.resolved_at)

        rows = (await self.db.scalars(select(AlertEmail).execution_options(populate_existing=True))).all()
        self.assertEqual([row.next_attempt_at for row in rows], [None, None])  # nothing left to send

        self.email.side_effect = None
        await self.emails_due()
        await worker.send_alert_emails()
        self.assertEqual(self.emailed(), ["ada", "bola"])  # only the first, failed tries

    async def test_an_email_that_fails_after_its_problem_was_fixed_is_not_tried_again(self):
        john = await self.event("John", "Ade", "09:00", calendar="unmapped")
        await worker.work_through_clinic(self.clinic.id)

        async def fixed_meanwhile(*, to, subject, body):
            [alert] = await self.alerts()
            await sync_alerts.resolve_alert(self.db, await self.fresh_clinic(), alert)  # while it was on its way
            raise ConnectionError("smtp down")
        self.email.side_effect = fixed_meanwhile
        await alert_emails.send_due(self.db, limit=1)  # one of the two: it fails
        self.email.side_effect = None
        await self.emails_due()
        await worker.send_alert_emails()
        self.assertEqual(len(self.email.await_args_list), 1)  # no retry about a problem that is gone

    async def test_a_manager_who_left_before_their_email_went_is_not_emailed(self):
        self.email.side_effect = ConnectionError("smtp down")
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()
        role = await self.db.scalar(select(RoleAssignment).where(RoleAssignment.user_id == self.bola.id))
        role.is_active = False
        await self.db.commit()

        self.email.side_effect = None
        await self.emails_due()
        await worker.send_alert_emails()
        self.assertEqual(self.emailed(), ["ada", "ada", "bola"])
        [alert] = await self.alerts()
        self.assertIsNotNone(alert.emailed_at)  # everyone who still manages the clinic has it

    async def test_an_email_being_sent_is_never_sent_again_by_another_job(self):
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await worker.work_through_clinic(self.clinic.id)
        started, other_job = [], []

        async def deliver(*, to, subject, body):
            if not started:  # while the first email is on its way, a second email job runs
                started.append(True)
                other_job.append(await alert_emails.send_due(self.db))
        self.email.side_effect = deliver
        await alert_emails.send_due(self.db)

        self.assertEqual(self.emailed(), ["ada", "bola"])  # each once, not twice
        self.assertEqual(other_job[0]["sent"], 1)  # it took the other one

    async def test_the_sweep_rings_the_email_job_only_when_an_email_is_due(self):
        await worker.sweep()
        self.ring_emails.assert_not_awaited()
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await worker.work_through_clinic(self.clinic.id)
        self.ring_emails.reset_mock()  # say Redis lost the job the line queued
        await worker.sweep()
        self.ring_emails.assert_awaited_once()

    async def test_the_email_job_is_the_function_it_names_on_its_own_queue(self):
        module, name = line_queue.EMAIL_JOB.rsplit(".", 1)
        self.assertEqual(module, worker.__name__)
        self.assertIs(getattr(worker, name), worker.alert_emails_job)
        module, name = line_queue.ACCOUNT_EMAIL_JOB.rsplit(".", 1)
        self.assertEqual(module, worker.__name__)
        self.assertIs(getattr(worker, name), worker.account_emails_job)
        from app.infrastructure.workers.__main__ import ROLES
        # Emails apart from the clinics' work (owner, 2026-12-10); sign-up codes first, then alert emails.
        self.assertEqual(ROLES, {"emails": ["account_emails", "alert_emails"], "clinics": ["appointments"]})


class NoteTests(ClinicLineTestCase):
    async def test_the_note_is_sent_with_the_new_appointment(self):
        await self.event("John", "Ade", "09:00", appointment="john", note="Bring x-rays")
        await self.run_line()
        self.assertEqual(self.od.creates[0]["Note"], "Bring x-rays")

    async def test_a_note_only_change_sends_just_the_note(self):
        await self.event("John", "Ade", "09:00", appointment="john", note="Bring x-rays")
        changed = await self.event("John", "Ade", "09:00", appointment="john", note="Bring x-rays and insurance card")
        await self.run_line()
        apt_num = self.od.creates[0]["AptNum"]
        self.assertEqual(self.od.notes, [(apt_num, "Bring x-rays and insurance card")])
        self.assertEqual(self.od.updates, [])  # the time, chair and status were not sent again
        self.assertEqual((await self.sync_log(changed)).operation, "updated")

    async def test_an_unchanged_or_empty_note_is_not_sent_again(self):
        await self.event("John", "Ade", "09:00", appointment="john", note="Bring x-rays")
        await self.event("John", "Ade", "09:00", appointment="john", note="Bring x-rays")
        await self.event("John", "Ade", "09:00", appointment="john", note="")  # leaves OpenDental's note alone
        await self.run_line()
        self.assertEqual(self.od.notes, [])

    async def test_a_moved_appointment_carries_its_changed_note(self):
        await self.event("John", "Ade", "09:00", appointment="john", note="First visit")
        await self.event("John", "Ade", "11:00", appointment="john", note="Moved: running late")
        await self.run_line()
        [(apt_num, update)] = self.od.updates
        self.assertEqual((update.AptDateTime, update.Note), ("2026-12-01 11:00:00", "Moved: running late"))
        self.assertEqual(self.od.notes, [])

    async def test_a_contact_with_no_email_note_or_dentist_is_still_booked(self):
        # Owner, 2026-12-07: email, note and dentist are optional; the patient is added and booked
        # without them, and nothing empty is kept in their place.
        event = await self.event("John", "Ade", "09:00", appointment="john")
        payload = {**decode_json_secret(event.payload), "Email": None, "Note": None, "Notes": None, "PriProv": None}
        event.payload = encrypt_json_secret(payload)
        await self.db.commit()
        await self.run_line()
        self.assertEqual((await self.reload(event)).processing_status, "processed")
        self.assertEqual(len(self.od.creates), 1)
        self.assertEqual(self.od.creates[0]["Note"], "")  # blank, OpenDental's own default for a note
        [patient] = (await self.db.scalars(select(Patients))).all()
        self.assertIsNone(patient.email)

    async def test_the_older_notes_field_still_works(self):
        event = await self.event("John", "Ade", "09:00", appointment="john")
        payload = {**decode_json_secret(event.payload), "Note": "", "Notes": "From the older field"}
        event.payload = encrypt_json_secret(payload)
        await self.db.commit()
        await self.run_line()
        self.assertEqual(self.od.creates[0]["Note"], "From the older field")


class OnlyScheduledPractice(OpenDentalPractice):
    """A dental system that books only appointments that are on (Dentrix and the others, through
    NexHealth): the core is told so by books_any_status."""
    name = "Dentrix"
    books_any_status = False


class OnlyScheduledSystemTests(ClinicLineTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        only = patch.object(line, "practice_system_for", lambda clinic: OnlyScheduledPractice(self.od))
        only.start()
        self.addCleanup(only.stop)
        # As the installed systems' settings save it: the same chairs for every status.
        rows = [{"calendar_id": "calendar", "operatories": [1, 2]}]
        self.clinic.operatory_calendar_map = {"Scheduled": rows, "Broken": rows, "Complete": rows}
        await self.db.commit()

    async def status_event(self, status, *, appointment="john", start="09:00"):
        event = await self.event("John", "Ade", start, appointment=appointment)
        event.payload = encrypt_json_secret({**decode_json_secret(event.payload), "status": status})
        await self.db.commit()
        return event

    async def test_a_new_appointment_the_crm_shows_cancelled_is_not_booked_and_not_billed(self):
        event = await self.status_event("Broken")
        await self.run_line()
        self.assertEqual(self.od.creates, [])
        self.assertEqual((await self.reload(event)).processing_status, "processed")
        log = await self.sync_log(event)
        self.assertEqual(log.operation, "skipped")
        self.assertFalse(log.is_billable)
        self.assertIn("Not booked in Dentrix: it takes only appointments that are on, and the CRM shows this one as "
                      "broken", log.reason)

    async def test_put_back_on_later_it_is_booked_then(self):
        await self.status_event("Broken")
        await self.run_line()
        scheduled = await self.status_event("Scheduled")
        await self.run_line()
        self.assertEqual(len(self.od.creates), 1)
        self.assertEqual((await self.reload(scheduled)).processing_status, "processed")

    async def test_one_already_booked_is_still_cancelled(self):
        await self.status_event("Scheduled")
        await self.run_line()
        cancelled = await self.status_event("Broken")
        await self.run_line()
        [(apt_num, update)] = self.od.updates
        self.assertEqual(apt_num, self.od.creates[0]["AptNum"])
        self.assertNotEqual((await self.sync_log(cancelled)).operation, "skipped")


class TimedOutBookingTests(ClinicLineTestCase):
    async def journal(self):
        return (await self.db.scalars(select(ExternalOperation).where(
            ExternalOperation.action == "appointment_create").execution_options(populate_existing=True))).all()

    async def test_a_booking_that_did_land_is_found_and_never_made_twice(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.lose_reply_to_next_create = True
        await self.run_line()  # OpenDental created it, but we never heard back
        self.assertEqual((await self.reload(john)).processing_status, "waiting")

        await self.due_now()
        await self.run_line()

        self.assertEqual(len(self.od.creates), 1)
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        row = await self.db.scalar(select(Appointments).filter_by(clinic_id=self.clinic.id))
        self.assertEqual(row.AptNum, self.od.creates[0]["AptNum"])
        [operation] = await self.journal()
        self.assertEqual(operation.state, "applied")

    async def test_a_booking_that_never_left_goes_out_next_time_without_waiting(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.cannot_reach_next_create = True
        await self.run_line()  # nothing reached OpenDental: the line pauses, as for any outage
        self.assertEqual((await self.reload(john)).processing_status, "waiting")
        [operation] = await self.journal()
        self.assertEqual((operation.state, operation.failure_code), ("failed", "not_sent:PracticeNotReached"))

        await self.due_now()  # OpenDental answers again
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")  # no ten-minute check
        self.assertEqual(len(self.od.creates), 1)

    async def test_a_booking_staff_moved_is_never_made_twice(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.lose_reply_to_next_create = True
        await self.run_line()  # OpenDental made it, but we never heard back
        [landed] = self.od.creates
        self.od.move(landed["AptNum"], chair=2, start="2026-12-01 11:00:00")  # staff moved it before we looked
        [operation] = await self.journal()
        operation.created_at = now() - timedelta(minutes=11)  # long past the time it could still land
        await self.db.commit()
        await self.due_now(john)
        await self.run_line()

        john = await self.reload(john)
        self.assertEqual(len(self.od.creates), 1)  # never booked again
        self.assertEqual(john.processing_status, "waiting")  # a person decides
        self.assertIn("Staff may have moved it", john.failure_reason)
        self.assertIn(f"AptNum {landed['AptNum']}", john.failure_reason)
        [alert] = await self.alerts()
        self.assertEqual((alert.audience, alert.code), ("internal", "outcome_unclear"))

    async def test_a_missing_booking_waits_ten_minutes_then_is_made(self):
        john = await self.event("John", "Ade", "09:00")
        self.od.lose_reply_to_next_create = True
        await self.run_line()
        self.od.chairs = {1: [], 2: []}  # this time it never reached OpenDental
        self.od.creates.clear()

        await self.due_now()
        await self.run_line()
        john = await self.reload(john)
        self.assertEqual((john.processing_status, john.attempt_count), ("waiting", 0))
        self.assertIn("no appointment for this patient", john.failure_reason)
        self.assertEqual(self.od.creates, [])  # not booked while it might still land

        [operation] = await self.journal()
        operation.created_at = now() - timedelta(minutes=11)
        await self.due_now(john)
        await self.run_line()

        self.assertEqual(len(self.od.creates), 1)
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        states = sorted(operation.state for operation in await self.journal())
        self.assertEqual(states, ["applied", "failed"])  # the old attempt is kept as evidence


class NotificationTests(ClinicLineTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = await self.user("manager", RoleType.MANAGER)
        self.staff = await self.user("staff", RoleType.STAFF)
        await self.event("John", "Ade", "09:00", calendar="unmapped")
        await self.run_line()

    async def test_each_member_sees_their_own_notification(self):
        page = await notification_service.list_notifications(self.db, user_id=self.staff.id, unread_only=False, limit=50)
        self.assertEqual(page.unread, 1)
        [item] = page.items
        self.assertEqual((item.clinic_name, item.problem, item.read_at, item.resolved_at),
                         ("Sunrise", "chair_mapping", None, None))
        self.assertIn("No chair is mapped", item.message)

    async def test_reading_marks_only_my_notification(self):
        [mine] = (await notification_service.list_notifications(
            self.db, user_id=self.staff.id, unread_only=True, limit=50)).items
        read = await notification_service.mark_notification_read(self.db, user_id=self.staff.id, notification_id=mine.id)
        self.assertIsNotNone(read.read_at)
        self.assertEqual((await notification_service.list_notifications(
            self.db, user_id=self.manager.id, unread_only=True, limit=50)).unread, 1)  # the manager's is untouched
        with self.assertRaises(NotFound):  # someone else's notification looks like no notification
            await notification_service.mark_notification_read(self.db, user_id=self.manager.id, notification_id=mine.id)

    async def test_read_all(self):
        self.assertEqual(await notification_service.mark_all_read(self.db, user_id=self.manager.id), 1)
        self.assertEqual((await notification_service.list_notifications(
            self.db, user_id=self.manager.id, unread_only=True, limit=50)).items, [])


class PatientChangeTests(ClinicLineTestCase):
    """The CRM put a different contact on an appointment that may already be in OpenDental.

    FumiSync never moves an appointment from one patient to another: the event is refused
    before anything is looked up or sent, and the clinic is told. An appointment that never
    reached OpenDental simply takes the new contact."""

    async def booked_row(self):
        return await self.db.scalar(select(Appointments).filter_by(clinic_id=self.clinic.id, event_id="apt-1")
                                    .execution_options(populate_existing=True))

    async def patient_of(self, row):
        return await self.db.get(Patients, row.pat_id)

    async def test_a_booked_appointment_moved_to_another_contact_is_refused_before_anything_is_sent(self):
        await self.event("John", "Ade", "09:00", appointment="apt-1")
        await self.run_line()
        [booked] = self.od.creates
        johns_patient = (await self.booked_row()).pat_id
        patients, searches = dict(self.od.patients), self.od.searches

        mary = await self.event("Mary", "Bello", "10:00", appointment="apt-1")  # another contact, and moved
        await self.run_line()

        self.assertEqual((await self.reload(mary)).processing_status, "needs_attention")
        self.assertEqual((self.od.patients, self.od.searches), (patients, searches))  # Mary not looked up or added
        self.assertEqual((self.od.creates, self.od.updates, self.od.notes), ([booked], [], []))
        self.assertEqual((await self.booked_row()).pat_id, johns_patient)
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(Patients)), 1)
        [alert] = [alert for alert in await self.alerts() if alert.code == "patient_changed"]
        self.assertIn("never moves an appointment from one patient to another", alert.message)
        for detail in ("John", "Ade", "Mary", "Bello"):
            self.assertNotIn(detail, alert.message)  # staff messages carry no patient details

    async def test_with_the_original_contact_back_the_change_goes_through(self):
        await self.event("John", "Ade", "09:00", appointment="apt-1")
        await self.run_line()
        mary = await self.event("Mary", "Bello", "10:00", appointment="apt-1")
        await self.run_line()
        john = await self.event("John", "Ade", "10:00", appointment="apt-1")  # the clinic put John back
        await self.run_line()
        self.assertEqual((await self.reload(john)).processing_status, "processed")
        [(apt_num, moved)] = self.od.updates
        self.assertEqual((apt_num, moved.AptDateTime), (self.od.creates[0]["AptNum"], "2026-12-01 10:00:00"))
        self.assertEqual((await self.reload(mary)).processing_status, "superseded")  # not retried into the dead queue
        [alert] = [alert for alert in await self.alerts() if alert.code == "patient_changed"]
        self.assertIsNotNone(alert.resolved_at)

    async def test_an_appointment_that_never_reached_opendental_takes_the_new_contact(self):
        john = await self.event("John", "Ade", "09:00", appointment="apt-1", calendar="unmapped")
        await self.run_line()  # no chair mapped: nothing was sent
        self.assertEqual(((await self.reload(john)).processing_status, self.od.creates), ("needs_attention", []))

        mary = await self.event("Mary", "Bello", "09:00", appointment="apt-1")
        await self.run_line()
        self.assertEqual((await self.reload(mary)).processing_status, "processed")
        [created] = self.od.creates
        marys_patient = await self.patient_of(await self.booked_row())
        self.assertEqual((created["PatNum"], self.od.patients[created["PatNum"]]["LName"]),
                         (marys_patient.pat_num, "Bello"))

    async def test_a_create_whose_answer_was_lost_counts_as_booked(self):
        await self.event("John", "Ade", "09:00", appointment="apt-1")
        self.od.lose_reply_to_next_create = True
        await self.run_line()  # it may be in OpenDental: nobody knows yet
        self.assertIsNone((await self.booked_row()).AptNum)
        service = AppointmentService(db=self.db, practice=OpenDentalPractice(self.od), clinic=self.clinic)
        with self.assertRaises(ClinicProblem) as refused:
            await service.refuse_patient_change("apt-1", "contact-Bello")
        self.assertEqual(refused.exception.code, "patient_changed")
        await service.refuse_patient_change("apt-1", "contact-Ade")  # the same contact is fine

    async def test_a_create_that_never_left_is_not_booked(self):
        await self.event("John", "Ade", "09:00", appointment="apt-1")
        self.od.cannot_reach_next_create = True
        await self.run_line()  # nothing reached OpenDental: the journal retires the attempt
        service = AppointmentService(db=self.db, practice=OpenDentalPractice(self.od), clinic=self.clinic)
        await service.refuse_patient_change("apt-1", "contact-Bello")  # free to take the new contact

    async def test_booking_itself_never_reuses_an_appointment_for_another_patient(self):
        await self.event("John", "Ade", "09:00", appointment="apt-1")
        await self.run_line()
        service = AppointmentService(db=self.db, practice=OpenDentalPractice(self.od), clinic=self.clinic)
        request = AppointmentRequest(
            date_str="2026-12-01", start_str="10:00", end_str="10:30", status="Scheduled", calendar_id="calendar",
            event_id="apt-1", contact_id="contact-Bello", pop_up="", commslog="", Note="",
            pat_Num=777, clinic_timezone="UTC", pat_id=uuid4())
        with self.assertRaises(ClinicProblem):
            await service.book(request)
        self.assertEqual(self.od.updates, [])


class PatientRecoveryTests(ClinicLineTestCase):
    """Adding John Smyth timed out (OpenDental added him; the answer was lost), and the CRM then
    corrected his surname to Smith.

    The earlier attempt is looked up by the details it sent, kept in the journal, never by the
    CRM's latest: a search for Smith would not find the Smyth it added, and after the ten-minute
    wait he would be added twice. Only once the attempt is settled as not done is today's
    identity looked up and, if need be, added."""

    def patients(self):
        return PatientService(self.db, OpenDentalPractice(self.od), self.clinic.id)

    def john(self, surname, first="John"):
        return patient_model(FName=first, LName=surname, Gender="Male", Birthdate="1990-01-01",
                             WirelessPhone="000", Email="patient@example.com")

    async def resolve(self, surname):
        return await self.patients().resolve_patnum(pat=self.john(surname), contact_id="contact-john")

    async def journal(self):
        return (await self.db.scalars(select(ExternalOperation).where(
            ExternalOperation.action == "patient_create").execution_options(populate_existing=True))).all()

    async def lost_reply(self):
        self.od.lose_reply_to_next_patient = True
        with self.assertRaises(OpenDentalUnavailableError):
            await self.resolve("Smyth")
        [attempt] = await self.journal()
        self.assertEqual(attempt.state, "uncertain")
        return attempt

    async def ten_minutes_pass(self):
        for attempt in await self.journal():
            attempt.created_at = now() - timedelta(minutes=11)
        await self.db.commit()

    async def test_the_patient_added_under_the_old_surname_is_found_and_never_added_twice(self):
        await self.lost_reply()
        await self.ten_minutes_pass()  # long enough that a search finding nothing would mean "not done"
        _, pat_num = await self.resolve("Smith")
        self.assertEqual((pat_num, [patient["LName"] for patient in self.od.patients.values()]), (101, ["Smyth"]))
        [attempt] = await self.journal()
        self.assertEqual(attempt.state, "applied")
        self.assertEqual((await self.resolve("Smith"))[1], 101)  # linked: later changes reuse it

    async def test_a_search_too_long_to_read_leaves_the_earlier_attempt_to_a_person(self):
        await self.lost_reply()  # John Smyth was added as 101; the answer was lost
        for pat_num in range(500, 600):  # OpenDental holds 100 more Smyths born that day,
            self.od.patients[pat_num] = {"PatNum": pat_num, "FName": "Other", "LName": "Smyth",
                                         "Birthdate": "1990-01-01"}
        self.od.ignores_offset = True  # and its list never ends
        await self.ten_minutes_pass()
        with self.assertRaisesRegex(OutcomeNeedsPerson, "more patients"):
            await self.resolve("Smith")
        [attempt] = await self.journal()
        self.assertEqual(attempt.state, "uncertain")  # not taken as added, nor as never added

    async def test_a_patient_never_added_is_added_with_the_corrected_details_after_the_wait(self):
        await self.lost_reply()
        self.od.patients.clear()  # this time it never reached OpenDental
        with self.assertRaises(OutcomeNotKnownYet):  # too early to call it not done
            await self.resolve("Smith")
        self.assertEqual(self.od.patients, {})

        await self.ten_minutes_pass()
        _, pat_num = await self.resolve("Smith")
        self.assertEqual([patient["LName"] for patient in self.od.patients.values()], ["Smith"])
        self.assertEqual(sorted(attempt.state for attempt in await self.journal()), ["applied", "failed"])

    async def test_someone_else_already_in_opendental_under_the_corrected_details_is_linked(self):
        await self.lost_reply()
        self.od.patients[101]["LName"] = "Smith"  # staff corrected the record it made, in OpenDental
        await self.ten_minutes_pass()
        _, pat_num = await self.resolve("Smith")  # not found as Smyth: not done; found as Smith: linked
        self.assertEqual((pat_num, len(self.od.patients)), (101, 1))

    async def test_a_similar_patient_under_the_details_sent_needs_a_person(self):
        await self.lost_reply()
        self.od.patients[101]["FName"] = "Jonathan"  # someone changed the record it made
        await self.ten_minutes_pass()
        with self.assertRaises(OutcomeNeedsPerson):
            await self.resolve("Smith")
        self.assertEqual(len(self.od.patients), 1)  # nobody added while a person decides

    async def test_a_patient_the_journal_saw_added_is_linked_whatever_the_crm_says_now(self):
        # OpenDental answered with his number and the journal kept it, but the worker stopped
        # before our patient row was linked to it.
        with patch.object(PatientService, "finalize_into_db", side_effect=RuntimeError("worker stopped")), \
                self.assertRaises(RuntimeError):
            await self.resolve("Smyth")
        await self.db.rollback()
        await self.db.refresh(self.clinic)  # the rollback expired it
        [attempt] = await self.journal()
        self.assertEqual(attempt.state, "succeeded")

        _, pat_num = await self.resolve("Smith")  # a search for Smith would not find him
        self.assertEqual((pat_num, [patient["LName"] for patient in self.od.patients.values()]), (101, ["Smyth"]))
        [attempt] = await self.journal()
        self.assertEqual((attempt.state, attempt.request_encrypted), ("applied", None))  # details let go

    async def test_an_attempt_whose_details_were_not_kept_needs_a_person(self):
        attempt = await self.lost_reply()
        attempt.request_encrypted = None  # started before requests were kept
        await self.db.commit()
        await self.ten_minutes_pass()
        with self.assertRaises(OutcomeNeedsPerson):
            await self.resolve("Smith")
        self.assertEqual(len(self.od.patients), 1)


class SharedSyncLogTests(ClinicLineTestCase):
    """A resend of a change shares its sync log, and the log's first success is final."""

    async def test_a_resend_that_goes_through_is_not_undone_by_the_older_copy(self):
        first = await self.event("John", "Ade", "09:00")
        resend = await self.event("John", "Ade", "09:00")  # the CRM sent the same change again
        self.assertEqual(first.sync_log_id, resend.sync_log_id)
        self.od.break_last_names.add("Ade")
        await self.run_line()  # both fail on our side and wait to retry
        self.od.break_last_names.clear()
        await self.due_now(resend)
        await self.run_line()  # the resend goes through; the older copy closes as superseded

        first, resend = await self.reload(first), await self.reload(resend)
        self.assertEqual((first.processing_status, resend.processing_status), ("superseded", "processed"))
        log = await self.sync_log(resend)
        self.assertEqual((log.sync_status, log.operation, log.is_billable, log.counts_toward_usage),
                         (SyncStatus.PROCESSED, "created", True, True))  # counted and billed, once
        self.assertEqual(len(self.od.creates), 1)

    async def test_no_later_write_changes_a_success(self):
        event = await self.event("John", "Ade", "09:00")
        logs = AppointmentSyncLogService(self.db)
        await logs.mark_success(await self.sync_log(event), operation="created", apt_num=7)
        writes = {
            "processing": lambda log: logs.mark_processing(log),
            "waiting": lambda log: logs.mark_waiting(log, reason="w", failure_source=SyncFailureSource.OPEN_DENTAL),
            "failure": lambda log: logs.mark_failure(log, reason="f", should_retry=False, operation=None,
                                                     failure_source=SyncFailureSource.CUSTOMER_CONFIGURATION),
            "superseded": lambda log: logs.mark_superseded(log, reason="s"),
            "operation": lambda log: logs.mark_operation(log, operation="update"),
            "success": lambda log: logs.mark_success(log, operation="unchanged", reason="again"),
        }
        for name, write in writes.items():
            with self.subTest(write=name):
                await write(await self.sync_log(event))
                log = await self.sync_log(event)
                self.assertEqual((log.sync_status, log.operation, log.is_billable, log.apt_num, log.attempt_count),
                                 (SyncStatus.PROCESSED, "created", True, 7, 0))

    async def test_a_superseded_change_can_still_go_through_later(self):
        event = await self.event("John", "Ade", "09:00")
        logs = AppointmentSyncLogService(self.db)
        await logs.mark_superseded(await self.sync_log(event), reason="a newer change went first")
        await logs.mark_success(await self.sync_log(event), operation="updated")
        log = await self.sync_log(event)
        self.assertEqual((log.sync_status, log.operation, log.is_billable), (SyncStatus.PROCESSED, "updated", True))

    async def test_a_kept_success_still_saves_the_callers_own_changes(self):
        event = await self.event("John", "Ade", "09:00")
        logs = AppointmentSyncLogService(self.db)
        await logs.mark_success(await self.sync_log(event), operation="created")
        event.failure_reason = "saved by the log write"  # callers rely on the write's commit
        await logs.mark_waiting(await self.sync_log(event), reason="w", failure_source=SyncFailureSource.NONE)
        await self.db.rollback()
        self.assertEqual((await self.reload(event)).failure_reason, "saved by the log write")


class WebhookTests(ClinicLineTestCase):
    """Accepting a webhook: the event, its sync log and its place in the line, all or nothing."""

    def ghl_payload(self, **overrides):
        return dict(event_id="apt-1", contact_id="contact-1", commslog="", status="Scheduled", Date="2026-12-01",
                    start_time="09:00", end_time="09:30", first_name="Ann", last_name="Cole", BirthDate="1990-01-01",
                    Gender="Female", calendar_id="calendar", Note="Bring x-rays", Notes=None, pop_up=None,
                    WirelessPhone="000", Email="ann@example.com", PriProv="1") | overrides

    async def accept(self, payload, *, queue=None):
        # Redis is not patched: acceptance must not need it (the test guard fails any Redis call).
        from app.services import crm_webhook_service as webhook
        self.queue = queue or AsyncMock(side_effect=lambda clinic_id, job_id: job_id)
        with patch.object(line_queue, "queue_clinic", self.queue):
            try:
                return await webhook.accept_webhook_event(self.db, await self.fresh_clinic(), crm_type="ghl",
                                                          payload=payload)
            except Exception:
                await self.db.refresh(self.clinic)  # the service rolled back, which expired it
                raise

    async def arrive(self, minutes_ago, **changes):
        """Accept a webhook as if it came minutes_ago, so each has its own time (SQLite keeps
        whole seconds, and the line takes the oldest first)."""
        events_before = {event.id for event in await self.saved(InboundEvent)}
        logs_before = {log.id for log in await self.saved(AppointmentSyncLog)}
        await self.accept(self.ghl_payload(**changes))
        [event] = [event for event in await self.saved(InboundEvent) if event.id not in events_before]
        event.received_at = now() - timedelta(minutes=minutes_ago)
        if event.sync_log_id not in logs_before:
            (await self.sync_log(event)).started_at = event.received_at
        await self.db.commit()
        return event

    async def saved(self, model):
        return (await self.db.scalars(select(model).execution_options(populate_existing=True))).all()

    async def test_the_event_joins_the_line_before_the_job_is_queued(self):
        seen = {}

        async def queue(clinic_id, job_id):
            # By the time the doorbell rings, the event is already committed and queued.
            [event] = await self.saved(InboundEvent)
            seen["status"], seen["job_id"] = event.processing_status, event.job_id
            return job_id

        response = await self.accept(self.ghl_payload(), queue=AsyncMock(side_effect=queue))

        [event] = await self.saved(InboundEvent)
        [sync_log] = await self.saved(AppointmentSyncLog)
        self.assertEqual(seen, {"status": "queued", "job_id": event.job_id})
        self.assertEqual(response["job_id"], event.job_id)
        self.queue.assert_awaited_once_with(self.clinic.id, job_id=event.job_id)  # no payload in the job
        self.assertEqual((event.sync_log_id, sync_log.inbound_event_id), (sync_log.id, event.id))

    async def test_the_payload_is_stored_once_and_the_detail_view_still_shows_it(self):
        from app.services.sync_log_service import build_clinic_sync_log_detail
        await self.accept(self.ghl_payload())
        [event] = await self.saved(InboundEvent)
        [sync_log] = await self.saved(AppointmentSyncLog)
        self.assertIsNone(sync_log.payload)  # the event holds the one copy
        self.assertEqual(decode_json_secret(event.payload)["Note"], "Bring x-rays")
        detail = await build_clinic_sync_log_detail(self.db, clinic_id=self.clinic.id, sync_log_id=sync_log.id)
        self.assertEqual(detail.payload, self.ghl_payload())  # what the frontend receives is unchanged

    async def test_nothing_is_saved_when_acceptance_fails_part_way(self):
        from app.services.errors import OperationFailed
        with patch.object(AppointmentSyncLogService, "build_sync_log", side_effect=RuntimeError("disk full")), \
             self.assertRaises(OperationFailed):
            await self.accept(self.ghl_payload())
        self.assertEqual((await self.saved(InboundEvent), await self.saved(AppointmentSyncLog)), ([], []))
        self.queue.assert_not_awaited()
        self.assertEqual((await self.accept(self.ghl_payload()))["status"], 202)  # the CRM's retry is no duplicate

    async def test_two_identical_webhooks_at_once_save_one_event(self):
        await self.accept(self.ghl_payload())
        real_find, real_key = AppointmentSyncLogService.find_sync_log, AppointmentSyncLogService.free_change_key
        tries = []

        # A second, identical webhook whose first look came before the first one's commit
        # landed: it saw no log, so it tries to create one under the same key.
        async def missed_it_the_first_time(service, data):
            tries.append(1)
            return None if len(tries) == 1 else await real_find(service, data)

        async def key_as_if_new(service, data):
            return service.build_change_key(data) if len(tries) == 1 else await real_key(service, data)

        with patch.object(AppointmentSyncLogService, "find_sync_log", missed_it_the_first_time), \
                patch.object(AppointmentSyncLogService, "free_change_key", key_as_if_new), \
                self.assertRaises(Conflict):
            await self.accept(self.ghl_payload())

        [event] = await self.saved(InboundEvent)
        [sync_log] = await self.saved(AppointmentSyncLog)
        self.assertEqual(event.sync_log_id, sync_log.id)
        self.assertEqual(len(tries), 2)  # the unique key stopped the copy; the retry found it a duplicate

    async def test_a_resend_within_five_minutes_of_the_latest_change_is_a_duplicate(self):
        await self.arrive(4)
        with self.assertRaises(Conflict):
            await self.accept(self.ghl_payload())
        self.assertEqual(len(await self.saved(InboundEvent)), 1)

    async def test_only_a_recent_copy_of_the_same_change_makes_a_duplicate(self):
        await self.arrive(10)
        await self.arrive(1, event_id="apt-2", contact_id="contact-2")  # another appointment, just now
        await self.arrive(0)  # a late resend of the first: saved, sharing its log
        self.assertEqual((len(await self.saved(InboundEvent)), len(await self.saved(AppointmentSyncLog))), (3, 2))

    async def test_moving_an_appointment_back_is_a_change_not_a_duplicate(self):
        # Booked for 09:00, moved to 10:00, then back to 09:00, all within three minutes: the
        # last payload is the first one again, but it follows a different change.
        await self.arrive(3)
        await self.arrive(2, start_time="10:00", end_time="10:30")
        await self.arrive(1)
        self.assertEqual(len(await self.saved(AppointmentSyncLog)), 3)

        await self.run_line()
        [booked] = [appointment for chair in self.od.chairs.values() for appointment in chair]
        self.assertEqual(booked["AptDateTime"], "2026-12-01 09:00:00")

    async def test_a_webhook_is_saved_while_redis_is_down(self):
        from redis.asyncio import Redis
        from redis.exceptions import ConnectionError as RedisDown
        from app.services.sync_log_events import publish_sync_log_changed
        # Every Redis call fails as in an outage: the live-update publish and the doorbell too.
        with patch.object(Redis, "execute_command", side_effect=RedisDown("Redis is down")), \
                patch("app.services.appointment_sync_log_helper.publish_sync_log_changed", publish_sync_log_changed), \
                self.assertLogs(level="WARNING"):
            result = await self.accept(self.ghl_payload(), queue=AsyncMock(side_effect=RedisDown("Redis is down")))
        [event] = await self.saved(InboundEvent)
        self.assertEqual((result["status"], event.processing_status), (202, "queued"))
        self.assertEqual(await line.wake_waiting_clinics(self.db), [self.clinic.id])  # the sweep finds it

    async def test_a_later_resend_shares_the_log_but_the_same_change_later_gets_its_own(self):
        # Resends come after the five minutes in which they would be answered as duplicates.
        scheduled = await self.arrive(30)
        resend = await self.arrive(20)
        cancelled = await self.arrive(15, status="Cancelled")
        scheduled_again = await self.arrive(10)  # the same payload as the first, after a different change
        resent_again = await self.arrive(2)

        self.assertEqual(resend.sync_log_id, scheduled.sync_log_id)  # a resend: the same change, one log
        self.assertNotIn(scheduled_again.sync_log_id, {scheduled.sync_log_id, cancelled.sync_log_id})
        self.assertEqual(resent_again.sync_log_id, scheduled_again.sync_log_id)
        first, again = await self.sync_log(scheduled), await self.sync_log(scheduled_again)
        self.assertEqual(again.change_key, f"{first.change_key}|{cancelled.sync_log_id}")
        self.assertEqual(len(await self.saved(AppointmentSyncLog)), 3)

    async def test_an_event_whose_job_cannot_be_queued_stays_in_the_line_for_the_sweep(self):
        with self.assertLogs("app.services.crm_webhook_service", "ERROR"):
            result = await self.accept(self.ghl_payload(), queue=AsyncMock(side_effect=ConnectionError("redis down")))
        [event] = await self.saved(InboundEvent)
        # Saved, so accepted: the CRM need not resend it, and a resend in the window is still a duplicate.
        self.assertEqual((result["status"], event.processing_status), (202, "queued"))
        with self.assertRaises(Conflict):
            await self.accept(self.ghl_payload())

        # The recovery sweep finds the clinic, and its line sends the event.
        self.assertEqual(await line.wake_waiting_clinics(self.db), [self.clinic.id])
        self.wake.assert_awaited_once_with(self.clinic.id)
        await self.run_line()
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    def test_the_doorbell_names_the_real_job(self):
        from rq.utils import import_attribute
        self.assertIs(import_attribute(line_queue.LINE_JOB), worker.work_through_clinic_job)
        self.assertIs(import_attribute(line_queue.STOP_CHANGES_JOB), worker.stop_practice_changes_job)

    async def test_the_job_that_stops_a_switched_off_clinics_changes_is_queued_at_once(self):
        with patch.object(appointments_queue, "enqueue") as enqueue:
            await line_queue.ring_stop_practice_changes(self.clinic.id)
        self.assertEqual(enqueue.call_args.args, (line_queue.STOP_CHANGES_JOB, self.clinic.id))
        self.assertNotIn("at", enqueue.call_args.kwargs)

    async def test_when_redis_fails_the_switch_off_still_happens_and_the_sweep_stops_it(self):
        with patch.object(appointments_queue, "enqueue", side_effect=ConnectionError("Redis down")), \
                self.assertLogs(line_queue.logger, "ERROR"):
            await line_queue.ring_stop_practice_changes(self.clinic.id)  # never raises


class ToolTests(ClinicLineTestCase):
    async def tool(self, command):
        import contextlib, io
        from tools import sync_line
        output = io.StringIO()
        session = MagicMock(__aenter__=AsyncMock(return_value=self.db), __aexit__=AsyncMock(return_value=False))
        with patch.object(sync_line, "AsyncSessionLocal", return_value=session), contextlib.redirect_stdout(output):
            await (sync_line.show_status() if command == "status" else sync_line.wake_all())
        return output.getvalue()

    async def test_status_shows_waiting_events_the_pause_and_open_alerts(self):
        await self.event("Ann", "Cole", "08:00", calendar="unmapped")
        await self.run_line()  # needs the clinic: an open alert
        await self.event("John", "Ade", "09:00")
        self.od.down = True
        await self.run_line()  # John waits for OpenDental
        await self.event("Mary", "Bello", "10:00")

        report = await self.tool("status")

        self.assertIn("Sunrise", report)
        self.assertIn("OpenDental paused until", report)
        self.assertRegex(report, r"waiting\s+1")
        self.assertRegex(report, r"queued\s+1")
        self.assertRegex(report, r"needs_attention\s+1")
        self.assertIn("chair_mapping", report)
        self.assertIn("emailed", report)  # no manager here, so the owner was emailed

    async def test_status_shows_the_dead_queue_and_how_to_resend(self):
        john = await self.event("John", "Ade", "09:00")
        john.processing_status = "dead"
        await self.db.commit()
        report = await self.tool("status")
        self.assertRegex(report, r"dead\s+1\s+oldest .*replay --clinic")

    async def test_status_reports_events_outside_the_line(self):
        john = await self.event("John", "Ade", "09:00")
        mary = await self.event("Mary", "Bello", "10:00")
        ann = await self.event("Ann", "Cole", "11:00")
        john.processing_status = "enqueue_failed"  # a status older code wrote
        mary.processing_status, ann.processing_status = "processed", "superseded"
        await self.db.commit()
        report = await self.tool("status")
        self.assertIn("OUTSIDE THE LINE", report)
        self.assertRegex(report, r"enqueue_failed\s+1\s+oldest")
        self.assertNotRegex(report, r"processed\s+1")  # done events are not reported

        john.processing_status = "queued"
        await self.db.commit()
        self.assertNotIn("OUTSIDE THE LINE", await self.tool("status"))

    async def test_wake_queues_one_job_per_clinic_with_waiting_events(self):
        await self.event("John", "Ade", "09:00")
        await self.event("Mary", "Bello", "10:00")
        report = await self.tool("wake")
        self.wake.assert_awaited_once_with(self.clinic.id)
        self.assertIn("1 clinic line", report)


class FakeSyncRedis:
    """The few synchronous Redis calls the sweep makes, with keys that expire on request."""

    def __init__(self):
        self.keys = {}
        self.down = False

    def set(self, key, value, *, nx=False, ex=None):
        if self.down:
            raise ConnectionError("Redis is down")
        if nx and key in self.keys:
            return None
        self.keys[key] = (value, ex)
        return True

    def delete(self, key):
        self.keys.pop(key, None)


class RecoverySweepTests(ClinicLineTestCase):
    """The worker rings lost lines itself: no cron job has to be set up for recovery."""

    def queue(self, *, enqueue_fails=False):
        redis = FakeSyncRedis()
        queue = MagicMock(connection=redis)
        if enqueue_fails:
            queue.enqueue.side_effect = ConnectionError("Redis is down")
        patcher = patch.object(line_queue, "appointments_queue", queue)
        patcher.start()
        self.addCleanup(patcher.stop)
        return redis, queue

    async def test_the_sweep_rings_every_clinic_with_work_due(self):
        await self.event("John", "Ade", "09:00")  # its job was lost: nothing rang the clinic
        self.assertEqual(await worker.sweep(), {"status": "swept", "woken": 1})
        self.wake.assert_awaited_once_with(self.clinic.id)

    async def test_one_sweep_per_interval_however_many_workers_check(self):
        redis, queue = self.queue()
        self.assertTrue(line_queue.queue_sweep())
        self.assertFalse(line_queue.queue_sweep())  # another worker, or the same one, too soon
        queue.enqueue.assert_called_once()
        self.assertEqual(queue.enqueue.call_args.args, (line_queue.SWEEP_JOB,))
        self.assertLess(redis.keys[line_queue.SWEEP_KEY][1], line_queue.SWEEP_EVERY)  # gone by the next check

        del redis.keys[line_queue.SWEEP_KEY]  # the interval is over
        self.assertTrue(line_queue.queue_sweep())
        self.assertEqual(queue.enqueue.call_count, 2)

    async def test_the_sweep_job_is_the_function_it_names(self):
        module, name = line_queue.SWEEP_JOB.rsplit(".", 1)
        self.assertEqual(module, worker.__name__)
        self.assertIs(getattr(worker, name), worker.sweep_job)

    async def test_a_redis_failure_never_stops_the_worker(self):
        redis, queue = self.queue()
        redis.down = True
        with self.assertLogs("app.infrastructure.line_queue", level="ERROR"):
            self.assertFalse(line_queue.queue_sweep())
        queue.enqueue.assert_not_called()

    async def test_a_sweep_that_could_not_be_queued_is_tried_again_at_the_next_check(self):
        redis, queue = self.queue(enqueue_fails=True)
        with self.assertLogs("app.infrastructure.line_queue", level="ERROR"):
            self.assertFalse(line_queue.queue_sweep())
        self.assertNotIn(line_queue.SWEEP_KEY, redis.keys)

    async def test_the_worker_queues_the_sweep_with_its_maintenance(self):
        from rq import Worker
        from app.infrastructure.workers.line_worker import LineWorker
        order = []
        with patch.object(Worker, "run_maintenance_tasks", lambda self: order.append("rq maintenance")), \
                patch.object(line_queue, "queue_sweep", lambda: order.append("sweep")):
            instance = LineWorker(["appointments"], connection=appointments_queue.connection, prepare_for_work=False)
            instance.run_maintenance_tasks()
        self.assertEqual(order, ["rq maintenance", "sweep"])
        self.assertEqual(instance.maintenance_interval, line_queue.SWEEP_EVERY)

    async def test_the_queues_take_turns_so_none_keeps_the_others_waiting(self):
        # Codex review, 2026-12-09: in a fixed order, a queue that never empties starved the rest.
        from app.infrastructure.workers import __main__ as start
        from app.infrastructure.workers.line_worker import LineWorker
        emails = start.ROLES["emails"]
        worker = LineWorker(emails, connection=appointments_queue.connection, prepare_for_work=False)
        waiting = {"account_emails": 100, "alert_emails": 2}  # a flood of sign-ups
        served = []
        for _ in range(5):  # as RQ does: the first queue in the worker's order with a job, then reorder
            queue = next(queue for queue in worker._ordered_queues if waiting[queue.name])
            waiting[queue.name] -= 1
            served.append(queue.name)
            worker.reorder_queues(reference_queue=queue)
        self.assertEqual(served, emails * 2 + ["account_emails"])
        self.assertEqual(waiting, {"account_emails": 97, "alert_emails": 0})


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()

    async def asyncTearDown(self):
        await close_local_session(self.db, self.engine)

    async def ready(self):
        from app.infrastructure import database
        with patch.object(database, "engine", self.engine):
            return await database.ping_db(check_schema=True)

    async def test_ready_when_the_schema_has_what_the_code_reads(self):
        self.assertEqual(await self.ready(), (True, "DB connection OK"))

    async def test_not_ready_when_a_migration_is_missing(self):
        from sqlalchemy import text
        async with self.engine.begin() as connection:
            await connection.execute(text("DROP TABLE user_notifications"))
        self.assertEqual(await self.ready(), (False, "Database schema upgrade required"))

    async def test_not_ready_without_the_alert_email_table(self):
        from sqlalchemy import text
        async with self.engine.begin() as connection:
            await connection.execute(text("DROP TABLE alert_emails"))  # f4a100000005
        self.assertEqual(await self.ready(), (False, "Database schema upgrade required"))

    async def test_not_ready_without_the_audit_log_columns(self):
        from sqlalchemy import text
        async with self.engine.begin() as connection:
            await connection.execute(text("ALTER TABLE audit_logs DROP COLUMN actor_name"))  # f4a100000006
        self.assertEqual(await self.ready(), (False, "Database schema upgrade required"))

    async def test_not_ready_without_the_wallet_names_or_addresses(self):
        from sqlalchemy import text
        for column in ("name", "address"):  # f4a100000019
            with self.subTest(column=column):
                async with self.engine.begin() as connection:
                    if column == "address":
                        await connection.execute(text("DROP INDEX uq_wallet_address"))
                    await connection.execute(text(f"ALTER TABLE wallets DROP COLUMN {column}"))
                self.assertEqual(await self.ready(), (False, "Database schema upgrade required"))
                await close_local_session(self.db, self.engine)
                self.db, self.engine = await local_session()  # a fresh database for the next one

    async def test_not_ready_without_the_indexes_that_refuse_duplicates(self):
        # f4a100000004 adds no table or column, only these: a check of tables and columns
        # alone would call a database without them ready, and two registrations of the same
        # clinic at the same moment would both go in.
        from sqlalchemy import text
        for index in ("uq_dso_clinic_number", "uq_standalone_clinic_name", "uq_pending_dso_invite",
                      "uq_pending_clinic_invite", "uq_wallet_address"):
            with self.subTest(index=index):
                async with self.engine.begin() as connection:
                    await connection.execute(text(f"DROP INDEX {index}"))
                with self.assertLogs("app.infrastructure.database", "WARNING") as logs:
                    self.assertEqual(await self.ready(), (False, "Database schema upgrade required"))
                self.assertIn(index, logs.output[0])  # which one, for whoever deploys
                await close_local_session(self.db, self.engine)
                self.db, self.engine = await local_session()  # a fresh database for the next one


if __name__ == "__main__":
    unittest.main()
