"""OpenDental -> GoHighLevel (owner, 2026-12-07/08): the front desk's changes reach marketing.

The appointments table is the logbook: an appointment we sync is found by its AptNum and updated
in GoHighLevel by its id, with no patient search; a new one is synced whatever its status, from a
chair in the clinic's chair map, after its contact is found (last name + mobile phone) or added. Our own
changes coming back, and appointments in chairs the clinic does not sync, never join the line.

SQLite, the real clinic line, a fake OpenDental and a fake GoHighLevel that behave like the real
ones where it matters: they remember what they are given, can be down, and can act and then lose
the reply.
"""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select

from app.domain.appointment_status import BROKEN, CANCELLED, COMPLETE, NO_SHOW, SCHEDULED
from app.domain.errors import UnexpectedAnswer
from app.domain.phone import e164
from app.infrastructure import line_queue
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.crm.ghl.account import GhlAccount
from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ghl.client import GhlAuthError, GhlNotFoundError, GhlRequestError, GhlUnavailableError
from app.integrations.crm.ghl.statuses import from_core, to_core
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.client import OpenDentalNotFoundError
from app.integrations.practice.opendental.events import OpenDentalEvents
from app.integrations.practice.ports import PracticeAppointment
from app.models.entities import (
    Appointments, ExternalOperation, InboundEvent, Patients, RegisteredClinics, SyncAlert, SyncDirection,
    SyncFailureSource, SyncStatus,
)
from app.security.encryption import decode_json_secret, decode_secret, encrypt_json_secret, encrypt_secret, hash_lookup
from app.services import clinic_line as line
from app.services import contact_creation, crm_appointment_service, reconciliation_service
from app.services.crm_appointment_service import CRM_NOT_DONE_AFTER
from app.services.booking_rules import (
    ALREADY_THERE, CHANGED_THERE_LATER, SEND, CrmSlot, against_the_crm, chair_calendars, crm_calendar_for,
    new_appointment_calendars,
)
from app.services.practice_webhook_service import accept_practice_changes
from clinic_rows import connections
from runtime_support import guarded_local_services
from test_clinic_line import ClinicLineTestCase, FakeOpenDental

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


def now():
    return datetime.now(timezone.utc)


def od_row(apt_num=700, *, patient=101, chair=1, start="2026-12-01 09:00:00", pattern="XXXXXX",
           status="Scheduled", clinic=1, **extra):
    """An appointment row as OpenDental's webhook sends it (30 minutes by default)."""
    return {"AptNum": apt_num, "PatNum": patient, "Op": chair, "AptDateTime": start, "Pattern": pattern,
            "AptStatus": status, "ClinicNum": clinic, "DateTStamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **extra}


# ------------------------------------------------------------------ fakes

class FakeOpenDentalPatients(FakeOpenDental):
    """The line's fake OpenDental, with the patient and procedure reads this direction needs."""

    def __init__(self):
        super().__init__()
        self.patient_rows = {101: {"PatNum": 101, "FName": "Ann", "LName": "Cole", "Birthdate": "1990-01-01",
                                   "WirelessPhone": "(555) 010-0123", "Email": "ann@example.com"}}
        self.procedures = []
        self.patient_reads = 0
        self.ignores_procedure_filters = False  # an OpenDental older than the AptNum/ProcDate filters

    async def get_patient(self, PatNum):
        self._answer()
        self.patient_reads += 1
        row = self.patient_rows.get(int(PatNum))
        if row is None:
            raise OpenDentalNotFoundError("OpenDental has no such record")
        return row

    async def get_procedurelogs(self, *, AptNum=None, PatNum=None, ProcDate=None, offset=0):
        self._answer()
        if self.ignores_procedure_filters:
            return self.procedures[offset:offset + 100]
        rows = [p for p in self.procedures if (AptNum is None or p["AptNum"] == AptNum)
                and (PatNum is None or p["PatNum"] == PatNum) and (ProcDate is None or p["ProcDate"] == ProcDate)]
        return rows[offset:offset + 100]


class FakeGhl:
    """GoHighLevel's client, as GhlAccount uses it."""
    location_id = "location"

    def __init__(self):
        self.contacts = {}
        self.appointments = {}
        self.searches = []
        self.contact_creates = []
        self.creates = []
        self.updates = []
        self.down = False
        self.keys_rejected = False
        self.lose_reply_to_next_create = False
        self.time_out_next_create = False  # nothing is booked, and the error looks like a lost reply
        self.lists_new_ones_late = False   # a new appointment is missing from contact searches for a while
        self.listed_late = set()
        self.lose_reply_to_next_contact = False  # the contact is added; the reply is lost
        self.time_out_next_contact = False       # nothing is added, and the error looks like a lost reply
        self.lists_new_contacts_late = False     # a new contact is missing from contact searches for a while
        self.contacts_listed_late = set()
        self.breaker_open = False  # too many recent failures: our side does not even call it
        self.ids = 0
        self.refuse_next_create = False  # GoHighLevel answers no (a calendar it does not know)

    def _answer(self):
        if self.breaker_open:
            raise CircuitBreakerOpenError("Circuit breaker OPEN: Too many recent failures. Try again later")
        if self.down:
            raise GhlUnavailableError("GoHighLevel is temporarily unavailable")
        if self.keys_rejected:
            raise GhlAuthError("GoHighLevel rejected clinic credentials")

    def _id(self, kind):
        self.ids += 1
        return f"{kind}-{self.ids}"

    def add_contact(self, last_name="Cole", phone="+15550100123", first_name="Ann"):
        contact_id = self._id("contact")
        self.contacts[contact_id] = {"id": contact_id, "firstName": first_name, "lastName": last_name, "phone": phone}
        return contact_id

    def change(self, event_id, *, start=None, end=None, status=None, updated=None):
        """Marketing edits the appointment in GoHighLevel (updated: when; now by default)."""
        appointment = self.appointments[event_id]
        if start:
            appointment["startTime"] = start
        if end:
            appointment["endTime"] = end
        if status:
            appointment["appointmentStatus"] = status
        appointment["dateUpdated"] = (updated or now()).isoformat()

    async def search_contacts(self, *, last_name, phone):
        self._answer()
        self.searches.append((last_name, phone))
        rows = [c for c in self.contacts.values() if c["lastName"].lower() == last_name.lower() and c["phone"] == phone
                and c.get("id") not in self.contacts_listed_late]
        return {"contacts": rows, "total": len(rows)}

    async def create_contact(self, body):
        self._answer()
        if self.time_out_next_contact:
            self.time_out_next_contact = False
            raise GhlUnavailableError("GoHighLevel connection failed")
        contact_id = self.add_contact(body.lastName, body.phone, body.firstName)
        self.contact_creates.append(body)
        if self.lists_new_contacts_late:
            self.contacts_listed_late.add(contact_id)
        if self.lose_reply_to_next_contact:
            self.lose_reply_to_next_contact = False
            raise GhlUnavailableError("GoHighLevel connection failed")  # added; the reply was lost
        return {"contact": {"id": contact_id}}

    def book_by_hand(self, contact_id, *, start, end, added="now", calendar="calendar"):
        """Someone books the contact in GoHighLevel itself. added: when (now by default); None:
        GoHighLevel's answer does not say."""
        event_id = self._id("ghl-by-hand")
        self.appointments[event_id] = {
            "id": event_id, "calendarId": calendar, "contactId": contact_id, "appointmentStatus": "confirmed",
            "startTime": start, "endTime": end, "dateUpdated": now().isoformat()}
        if added is not None:
            self.appointments[event_id]["dateAdded"] = (now() if added == "now" else added).isoformat()
        return event_id

    async def get_appointment(self, event_id):
        self._answer()
        if event_id not in self.appointments:
            raise GhlNotFoundError("GoHighLevel has no such record")
        return {"event": dict(self.appointments[event_id])}

    async def get_contact_appointments(self, contact_id):
        self._answer()
        return {"events": [dict(a) for a in self.appointments.values()
                           if a["contactId"] == contact_id and a["id"] not in self.listed_late]}

    async def create_appointments(self, body):
        self._answer()
        if self.refuse_next_create:
            self.refuse_next_create = False
            raise GhlRequestError("GoHighLevel refused the request: calendar not found")
        if self.time_out_next_create:
            self.time_out_next_create = False
            raise GhlUnavailableError("GoHighLevel connection failed")
        event_id = self._id("ghl-appointment")
        self.appointments[event_id] = {
            "id": event_id, "calendarId": body.calendarId, "contactId": body.contactId,
            "appointmentStatus": body.appointmentStatus, "startTime": body.startTime.isoformat(),
            "endTime": body.endTime.isoformat(), "dateAdded": now().isoformat(), "dateUpdated": now().isoformat()}
        self.creates.append(body)
        if self.lists_new_ones_late:
            self.listed_late.add(event_id)
        if self.lose_reply_to_next_create:
            self.lose_reply_to_next_create = False
            raise GhlUnavailableError("GoHighLevel connection failed")  # booked; the reply was lost
        return dict(self.appointments[event_id])

    async def update_appointments(self, body, event_id):
        self._answer()
        if event_id not in self.appointments:
            raise GhlNotFoundError("GoHighLevel has no such record")
        self.appointments[event_id].update(
            calendarId=body.calendarId, startTime=body.startTime.isoformat(), endTime=body.endTime.isoformat(),
            appointmentStatus=body.appointmentStatus, dateUpdated=now().isoformat())
        self.updates.append((event_id, body))
        return {}


# ------------------------------------------------------------------ the core's rules

class StatusWordTests(unittest.TestCase):
    def test_ghl_words_become_the_cores_and_back(self):
        self.assertEqual(to_core("confirmed"), (SCHEDULED, None))
        self.assertEqual(to_core("new"), (SCHEDULED, None))
        self.assertEqual(to_core("cancelled"), (BROKEN, CANCELLED))
        self.assertEqual(to_core("noshow"), (BROKEN, NO_SHOW))
        self.assertEqual(to_core("showed"), (COMPLETE, None))
        self.assertEqual(from_core(SCHEDULED), "confirmed")
        self.assertEqual(from_core(COMPLETE), "showed")
        self.assertEqual(from_core(BROKEN, NO_SHOW), "noshow")
        self.assertEqual(from_core(BROKEN, CANCELLED), "cancelled")
        self.assertEqual(from_core(BROKEN, None), "cancelled")  # the office charts no code: cancelled

    def test_a_workflow_that_already_sends_opendentals_words_keeps_working(self):
        self.assertEqual(to_core("Scheduled"), (SCHEDULED, None))
        self.assertEqual(to_core(" broken "), (BROKEN, None))
        self.assertEqual(to_core("invalid"), ("invalid", None))  # unknown: passed on, so it is refused and shown

    def test_the_crm_webhook_hands_the_core_its_own_words(self):
        change = GhlCrm().to_change({"status": "confirmed", "event_id": "e", "contact_id": "c"})
        self.assertEqual(change.status, SCHEDULED)


class PhoneTests(unittest.TestCase):
    def test_phones_as_staff_type_them_become_e164(self):
        cases = {"(555) 010-0123": "+15550100123", "555.010.0123": "+15550100123", "1-555-010-0123": "+15550100123",
                 "+44 20 7946 0000": "+442079460000"}
        for typed, sent in cases.items():
            with self.subTest(typed=typed):
                self.assertEqual(e164(typed), sent)

    def test_a_number_that_cannot_be_read_is_not_guessed(self):
        for typed in ("", None, "010-0123", "2-555-010-0123", "+12", "ext 12"):
            with self.subTest(typed=typed):
                self.assertIsNone(e164(typed))


class CalendarRuleTests(unittest.TestCase):
    def clinic(self, chair_map):
        from types import SimpleNamespace
        return SimpleNamespace(operatory_calendar_map=chair_map)

    def test_the_chair_decides_the_calendar(self):
        clinic = self.clinic({"Scheduled": [{"calendar_id": "insurance", "operatories": [1]},
                                            {"calendar_id": "cash", "operatories": [2]}]})
        self.assertEqual(crm_calendar_for(clinic, status=SCHEDULED, chair=2, current="insurance"), "cash")
        self.assertEqual(chair_calendars(clinic, SCHEDULED, 1), ["insurance"])
        self.assertEqual(chair_calendars(clinic, SCHEDULED, 9), [])

    def test_a_broken_appointment_left_in_its_chair_keeps_a_calendar_mapped_for_broken(self):
        clinic = self.clinic({"Scheduled": [{"calendar_id": "main", "operatories": [1]},
                                            {"calendar_id": "cash", "operatories": [2]}],
                              "Broken": [{"calendar_id": "main", "operatories": [8]},
                                         {"calendar_id": "cash", "operatories": [9]}]})
        self.assertEqual(crm_calendar_for(clinic, status=BROKEN, chair=1, current="main"), "main")
        self.assertEqual(crm_calendar_for(clinic, status=BROKEN, chair=2, current="cash"), "cash")

    def test_a_separate_broken_calendar_takes_broken_appointments(self):
        clinic = self.clinic({"Scheduled": [{"calendar_id": "main", "operatories": [1]}],
                              "Broken": [{"calendar_id": "broken", "operatories": [9]}]})
        self.assertEqual(crm_calendar_for(clinic, status=BROKEN, chair=1, current="main"), "broken")

    def test_a_status_the_map_does_not_list_keeps_its_calendar(self):
        clinic = self.clinic({"Scheduled": [{"calendar_id": "main", "operatories": [1]}]})
        self.assertEqual(crm_calendar_for(clinic, status=COMPLETE, chair=1, current="main"), "main")

    def test_a_new_appointment_in_any_status_goes_where_its_chair_puts_it(self):
        clinic = self.clinic({"Scheduled": [{"calendar_id": "main", "operatories": [1]},
                                            {"calendar_id": "cash", "operatories": [2]}],
                              "Broken": [{"calendar_id": "broken", "operatories": [9]}]})
        self.assertEqual(new_appointment_calendars(clinic, SCHEDULED, 2), ["cash"])
        self.assertEqual(new_appointment_calendars(clinic, BROKEN, 9), ["broken"])  # its chair under its status
        self.assertEqual(new_appointment_calendars(clinic, BROKEN, 1), ["broken"])  # left in its own chair
        self.assertEqual(new_appointment_calendars(clinic, COMPLETE, 2), ["cash"])  # a status the map does not list
        for status in (SCHEDULED, BROKEN, COMPLETE):
            with self.subTest(status=status):
                self.assertEqual(new_appointment_calendars(clinic, status, 7), [])  # a chair not in the map
                self.assertEqual(new_appointment_calendars(clinic, status, None), [])

    def test_a_new_broken_one_stays_on_its_chairs_calendar_when_the_map_lists_that_for_broken(self):
        clinic = self.clinic({"Scheduled": [{"calendar_id": "main", "operatories": [1]},
                                            {"calendar_id": "cash", "operatories": [2]}],
                              "Broken": [{"calendar_id": "main", "operatories": [8]},
                                         {"calendar_id": "cash", "operatories": [9]}]})
        self.assertEqual(new_appointment_calendars(clinic, BROKEN, 2), ["cash"])
        self.assertEqual(new_appointment_calendars(clinic, BROKEN, 1), ["main"])

    def test_a_new_appointment_the_map_cannot_place_gets_every_candidate_for_a_person(self):
        clinic = self.clinic({"Scheduled": [{"calendar_id": "main", "operatories": [1]},
                                            {"calendar_id": "x", "operatories": [3]}, {"calendar_id": "y", "operatories": [3]}],
                              "Broken": [{"calendar_id": "a", "operatories": [8]}, {"calendar_id": "b", "operatories": [9]}]})
        self.assertEqual(new_appointment_calendars(clinic, BROKEN, 1), ["a", "b"])
        self.assertEqual(new_appointment_calendars(clinic, COMPLETE, 3), ["x", "y"])
        self.assertEqual(new_appointment_calendars(clinic, SCHEDULED, 3), ["x", "y"])

    def test_when_the_map_cannot_say_a_person_decides(self):
        clinic = self.clinic({"Broken": [{"calendar_id": "a", "operatories": [8]}, {"calendar_id": "b", "operatories": [9]}],
                              "Scheduled": [{"calendar_id": "x", "operatories": [1]}, {"calendar_id": "y", "operatories": [1]}]})
        self.assertIsNone(crm_calendar_for(clinic, status=BROKEN, chair=1, current="main"))
        self.assertIsNone(crm_calendar_for(clinic, status=SCHEDULED, chair=1, current="main"))
        self.assertEqual(crm_calendar_for(clinic, status=SCHEDULED, chair=1, current="y"), "y")


class AgainstTheCrmTests(unittest.TestCase):
    nine = CrmSlot("cal", datetime(2026, 12, 1, 9), datetime(2026, 12, 1, 9, 30), SCHEDULED)
    eleven = CrmSlot("cal", datetime(2026, 12, 1, 11), datetime(2026, 12, 1, 11, 30), SCHEDULED)
    ten = CrmSlot("cal", datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 10, 30), SCHEDULED)
    arrived = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)

    def test_a_crm_that_already_shows_it_needs_nothing(self):
        self.assertEqual(against_the_crm(self.eleven, wanted=self.eleven, last_seen=self.nine,
                                         crm_changed_at=None, change_arrived_at=None), ALREADY_THERE)

    def test_a_crm_nobody_changed_since_gets_the_change(self):
        self.assertEqual(against_the_crm(self.nine, wanted=self.eleven, last_seen=self.nine,
                                         crm_changed_at=self.arrived + timedelta(hours=1),
                                         change_arrived_at=self.arrived), SEND)

    def test_a_crm_edit_that_changes_nothing_we_sync_does_not_block_the_change(self):
        # A note or a host changed in the CRM moves its "last updated" time, not the appointment.
        self.assertEqual(against_the_crm(self.nine, wanted=self.eleven, last_seen=self.nine,
                                         crm_changed_at=self.arrived + timedelta(hours=1),
                                         change_arrived_at=self.arrived), SEND)

    def test_a_later_crm_change_stands_and_an_earlier_one_is_replaced(self):
        later = against_the_crm(self.ten, wanted=self.eleven, last_seen=self.nine,
                                crm_changed_at=self.arrived + timedelta(minutes=5), change_arrived_at=self.arrived)
        earlier = against_the_crm(self.ten, wanted=self.eleven, last_seen=self.nine,
                                  crm_changed_at=self.arrived - timedelta(minutes=5), change_arrived_at=self.arrived)
        self.assertEqual((later, earlier), (CHANGED_THERE_LATER, SEND))

    def test_an_unknown_broken_kind_shows_as_cancelled(self):
        unknown = CrmSlot("cal", self.nine.start, self.nine.end, BROKEN, None)
        self.assertEqual(unknown, CrmSlot("cal", self.nine.start, self.nine.end, BROKEN, CANCELLED))
        self.assertNotEqual(unknown, CrmSlot("cal", self.nine.start, self.nine.end, BROKEN, NO_SHOW))
        self.assertEqual(CrmSlot("cal", self.nine.start, self.nine.end, SCHEDULED, NO_SHOW).broken_kind, None)


# ------------------------------------------------------------------ the adapters

class OpenDentalWebhookTests(unittest.TestCase):
    events = OpenDentalEvents()

    def test_only_the_clinics_own_customer_key_is_the_sender(self):
        keys = {"developer_key": "dev", "customer_key": "customer-key"}
        self.assertTrue(self.events.is_sender(headers={"authorization": "customer-key"}, keys=keys))
        for headers in ({"Authorization": "dev"}, {"Authorization": ""}, {}, {"Authorization": "customer-key2"}):
            with self.subTest(headers=headers):
                self.assertFalse(self.events.is_sender(headers=headers, keys=keys))
        self.assertFalse(self.events.is_sender(headers={"Authorization": ""}, keys={"customer_key": None}))

    def test_each_row_is_read_in_the_cores_words(self):
        [event] = self.events.read_events(headers={"Event-Type": "WatchTable: Appointment"},
                                          body=[od_row(start="2026-12-01 09:00:00", pattern="//XXXX//")])
        change = self.events.to_change(event)
        self.assertEqual((change.appointment_id, change.patient_id, change.chair, change.status, change.clinic_number),
                         (700, 101, 1, SCHEDULED, 1))
        self.assertEqual((change.start, change.end), (datetime(2026, 12, 1, 9), datetime(2026, 12, 1, 9, 40)))
        self.assertEqual((change.entered_at, change.new_patient), (None, None))  # the row does not say

    def test_when_it_was_entered_and_a_first_visit_are_read_for_the_dashboard(self):
        row = od_row(SecDateTEntry="2026-11-20 16:45:10", IsNewPatient="true")
        change = self.events.to_change({"table": "Appointment", "row": row})
        self.assertEqual((change.entered_at, change.new_patient), (datetime(2026, 11, 20, 16, 45, 10), True))
        self.assertFalse(self.events.to_change({"table": "Appointment", "row": od_row(IsNewPatient="false")}).new_patient)

    def test_opendentals_statuses_in_the_cores_words(self):
        cases = {"Scheduled": SCHEDULED, "ASAP": SCHEDULED, "Complete": COMPLETE, "Broken": BROKEN,
                 "UnschedList": BROKEN, "Planned": None, "PtNote": None}
        for sent, core in cases.items():
            with self.subTest(sent=sent):
                self.assertEqual(self.events.to_change({"table": "Appointment", "row": od_row(status=sent)}).status, core)

    def test_an_appointment_off_the_schedule_has_no_time_and_no_chair(self):
        change = self.events.to_change({"table": "Appointment", "row": od_row(status="UnschedList", chair=0, clinic=0,
                                                                                start="0001-01-01 00:00:00")})
        self.assertEqual((change.start, change.end, change.chair, change.clinic_number), (None, None, None, None))

    def test_the_appointment_read_again_is_in_the_same_words_as_the_webhook(self):
        saved = self.events.to_change({"table": "Appointment", "row": od_row(clinic=3)})
        now_shown = PracticeAppointment(appointment_id=700, patient_id=102, chair=2, start=datetime(2026, 12, 1, 14),
                                        end=datetime(2026, 12, 1, 14, 30), status="Complete", completed=True,
                                        changed_at=datetime(2026, 12, 1, 15), read_at=None)
        change = self.events.as_change(saved, now_shown)
        self.assertEqual((change.appointment_id, change.patient_id, change.chair, change.status, change.clinic_number,
                          change.deleted), (700, 102, 2, COMPLETE, 3, False))
        self.assertEqual((change.start, change.end, change.changed_at),
                         (datetime(2026, 12, 1, 14), datetime(2026, 12, 1, 14, 30), datetime(2026, 12, 1, 15)))
        for sent, core in {"UnschedList": BROKEN, "ASAP": SCHEDULED, "Planned": None}.items():
            with self.subTest(sent=sent):
                self.assertEqual(self.events.as_change(saved, replace(now_shown, status=sent)).status, core)
        off_schedule = replace(now_shown, status="UnschedList", chair=None, start=datetime(1, 1, 1),
                               end=datetime(1, 1, 1, 0, 30))
        change = self.events.as_change(saved, off_schedule)
        self.assertEqual((change.start, change.end, change.chair, change.status), (None, None, None, BROKEN))

    def test_an_appointment_no_longer_there_reads_as_deleted(self):
        saved = self.events.to_change({"table": "Appointment", "row": od_row(clinic=3)})
        change = self.events.as_change(saved, None)
        self.assertEqual((change.appointment_id, change.clinic_number, change.deleted, change.status),
                         (700, 3, True, None))

    def test_a_deleted_appointment_carries_its_number(self):
        for row in ({"AptNum": 700}, {"ObjectNum": 700, "ObjectType": 0}):
            with self.subTest(row=row):
                [event] = self.events.read_events(headers={"Event-Type": "WatchTable: AppointmentDeleted"}, body=[row])
                change = self.events.to_change(event)
                self.assertTrue(change.deleted)
                self.assertEqual(change.appointment_id, 700)

    def test_without_the_header_the_rows_are_appointments_and_ui_events_are_not(self):
        self.assertEqual(len(self.events.read_events(headers={}, body=[od_row()])), 1)
        self.assertEqual(self.events.read_events(headers={"Event-Type": "UiEventType: PatientSelected"},
                                                 body={"PatNum": 1}), [])
        self.assertEqual(self.events.read_events(headers={"Event-Type": "WatchTable: Patient"}, body=[{"PatNum": 1}]), [])

    def test_every_row_of_a_watched_table_reaches_the_intake_read_or_not(self):
        # The intake holds the ones it cannot read for our team (services.quarantine): none is dropped here.
        rows = [od_row(apt_num=1), {"AptNum": 2, "AptDateTime": "soon"}, "not a row", od_row(apt_num=3, pattern="")]
        events = self.events.read_events(headers={}, body=rows)
        self.assertEqual([event["row"] for event in events], rows)
        readable = []
        for event in events:
            try:
                readable.append(self.events.to_change(event).appointment_id)
            except UnexpectedAnswer:
                pass
        self.assertEqual(readable, [1])
        self.assertEqual(self.events.read_events(headers={}, body=None), [])


class OpenDentalPatientAndBreakTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.od = FakeOpenDentalPatients()
        self.practice = OpenDentalPractice(self.od)

    async def test_a_patients_details(self):
        details = await self.practice.patient(101)
        self.assertEqual((details.first_name, details.last_name, details.birth_date, details.mobile_phone, details.email),
                         ("Ann", "Cole", "1990-01-01", "(555) 010-0123", "ann@example.com"))
        self.assertIsNone(await self.practice.patient(999))
        self.od.patient_rows[5] = {"PatNum": 6}
        with self.assertRaises(UnexpectedAnswer):
            await self.practice.patient(5)

    async def test_the_break_code_on_the_appointment_says_why_it_broke(self):
        self.od.procedures = [{"ProcNum": 1, "PatNum": 101, "AptNum": 700, "procCode": "D9986", "ProcDate": "2026-11-30"}]
        self.assertEqual(await self.practice.broken_kind(700, 101, broken_on=date(2026, 11, 30)), NO_SHOW)

    async def test_else_the_patients_code_charted_the_day_it_broke(self):
        self.od.procedures = [
            {"ProcNum": 1, "PatNum": 101, "AptNum": 0, "procCode": "D9987", "ProcDate": "2026-11-30"},
            {"ProcNum": 2, "PatNum": 101, "AptNum": 0, "procCode": "D9986", "ProcDate": "2026-10-01"},  # another day
            {"ProcNum": 3, "PatNum": 102, "AptNum": 0, "procCode": "D9986", "ProcDate": "2026-11-30"},  # another patient
        ]
        self.assertEqual(await self.practice.broken_kind(700, 101, broken_on=date(2026, 11, 30)), CANCELLED)
        self.assertIsNone(await self.practice.broken_kind(700, 101, broken_on=None))
        self.assertIsNone(await self.practice.broken_kind(700, 101, broken_on=date(2026, 9, 1)))

    async def test_an_opendental_that_ignores_the_filters_still_gives_this_appointments_code(self):
        self.od.ignores_procedure_filters = True
        self.od.procedures = [
            {"ProcNum": 1, "PatNum": 101, "AptNum": 0, "procCode": "D9987", "ProcDate": "2026-11-30"},
            {"ProcNum": 2, "PatNum": 101, "AptNum": 0, "procCode": "D9986", "ProcDate": "2026-10-01"},
            {"ProcNum": 3, "PatNum": 102, "AptNum": 0, "procCode": "D9986", "ProcDate": "2026-11-30"},
            {"ProcNum": 4, "PatNum": 101, "AptNum": 655, "procCode": "D9986", "ProcDate": "2026-11-30"},
        ]
        self.assertEqual(await self.practice.broken_kind(700, 101, broken_on=date(2026, 11, 30)), CANCELLED)


class GhlAccountTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ghl = FakeGhl()
        self.account = GhlAccount(self.ghl, timezone="America/New_York")

    async def test_contacts_are_found_by_last_name_and_phone(self):
        self.ghl.add_contact("Cole", "+15550100123")
        self.ghl.add_contact("Cole", "+15550109999")
        [found] = await self.account.find_contacts(last_name="COLE", phone="+15550100123")
        self.assertEqual((found.first_name, found.last_name, found.birth_date), ("Ann", "Cole", None))

    async def test_a_contacts_birth_date_is_read_as_a_day_or_not_at_all(self):
        for written, read in (("1990-01-01", "1990-01-01"), ("1990-01-01T00:00:00.000Z", "1990-01-01"),
                              ("", None), ("soon", None), (19900101, None), (None, None)):
            with self.subTest(written=written):
                self.ghl.contacts.clear()
                contact = self.ghl.add_contact()
                self.ghl.contacts[contact]["dateOfBirth"] = written
                [found] = await self.account.find_contacts(last_name="Cole", phone="+15550100123")
                self.assertEqual(found.birth_date, read)

    async def test_times_are_read_with_their_offset_or_on_the_locations_clock(self):
        self.ghl.appointments["a"] = {"id": "a", "calendarId": "cal", "contactId": "c", "appointmentStatus": "noshow",
                                      "startTime": "2026-12-01T09:00:00-05:00", "endTime": "2026-12-01 09:30:00",
                                      "dateUpdated": "2026-11-30T12:00:00Z"}
        appointment = await self.account.appointment("a")
        self.assertEqual(appointment.start, datetime(2026, 12, 1, 14, tzinfo=timezone.utc))
        self.assertEqual(appointment.end, datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc))
        self.assertEqual((appointment.status, appointment.broken_kind), (BROKEN, NO_SHOW))
        self.assertEqual(appointment.changed_at, datetime(2026, 11, 30, 12, tzinfo=timezone.utc))
        self.assertIsNone(await self.account.appointment("gone"))

    async def test_an_answer_without_what_we_read_is_refused(self):
        self.ghl.appointments["a"] = {"id": "a", "startTime": "soon", "endTime": "later"}
        with self.assertRaises(UnexpectedAnswer):
            await self.account.appointment("a")
        self.ghl.contacts["x"] = {"firstName": "No", "lastName": "Id", "phone": "+15550100123"}
        with self.assertRaises(UnexpectedAnswer):
            await self.account.find_contacts(last_name="Id", phone="+15550100123")


# ------------------------------------------------------------------ the whole way, on the clinic's line

class PracticeToCrmTestCase(ClinicLineTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.od = FakeOpenDentalPatients()  # the line's practice_system_for reads self.od when it is called
        self.ghl = FakeGhl()
        # The clinic's first load is finished: from now on its OpenDental's changes are taken.
        self.clinic.connection("practice").first_load_done_at = now() - timedelta(days=1)
        await self.db.commit()
        crm = patch.object(line, "crm_account_for", lambda clinic: GhlAccount(self.ghl, timezone=clinic.clinic_timezone))
        crm.start()
        self.addCleanup(crm.stop)

    async def deliver(self, *rows, table="Appointment", key="key"):
        """OpenDental's webhook, as the route hands it on: its reader, then the acceptance. The
        fake OpenDental then shows each row as sent, as the real one shows what it sends."""
        for row in rows:
            apt_num = row.get("AptNum") or row.get("ObjectNum")
            chair, shown = self.od.find(apt_num)
            if shown is not None:
                self.od.chairs[chair].remove(shown)
            if table == "Appointment":
                self.od.chairs.setdefault(row["Op"], []).append(dict(row))
        reader = OpenDentalEvents()
        events = reader.read_events(headers={"Authorization": key, "Event-Type": f"WatchTable: {table}"}, body=list(rows))
        before = {event.id for event in await self.practice_events()}
        with patch.object(line_queue, "queue_clinic", AsyncMock()):
            result = await accept_practice_changes(self.db, await self.fresh_clinic(), events=events, reader=reader)
        # SQLite keeps whole seconds: deliveries in one second would look simultaneous. PostgreSQL
        # keeps microseconds, and each change is saved in its own transaction, so they never are.
        last = max((event.received_at for event in await self.practice_events() if event.id in before), default=None)
        for event in await self.practice_events():
            if event.id not in before and last is not None and event.received_at <= last:
                event.received_at = last + timedelta(seconds=1)
            last = max(last, event.received_at) if last is not None else event.received_at
        await self.db.commit()
        return result

    async def practice_events(self):
        return (await self.db.scalars(select(InboundEvent).where(InboundEvent.origin == "practice")
                                      .order_by(InboundEvent.received_at).execution_options(populate_existing=True))).all()

    async def appointment(self, apt_num=700):
        return await self.db.scalar(select(Appointments).filter_by(AptNum=apt_num)
                                    .execution_options(populate_existing=True))

    async def booked(self, row=None):
        """Mr. Cole's front-desk booking, copied to GoHighLevel."""
        await self.deliver(row or od_row())
        await self.run_line()
        return await self.appointment()

    async def open_codes(self):
        return {alert.code for alert in await self.alerts() if alert.resolved_at is None}


class NewAppointmentTests(PracticeToCrmTestCase):
    async def test_a_front_desk_booking_adds_the_contact_and_the_appointment_to_ghl(self):
        result = await self.deliver(od_row())
        self.assertEqual((result["received"], result["queued"]), (1, 1))
        await self.run_line()

        [contact] = self.ghl.contact_creates
        self.assertEqual((contact.firstName, contact.lastName, contact.phone, contact.email, contact.dateOfBirth),
                         ("Ann", "Cole", "+15550100123", "ann@example.com", "1990-01-01"))
        [booking] = self.ghl.creates
        self.assertEqual((booking.calendarId, booking.appointmentStatus, booking.toNotify, booking.assignedUserId),
                         ("calendar", "confirmed", True, None))
        self.assertEqual((booking.startTime, booking.endTime),
                         (datetime(2026, 12, 1, 9, tzinfo=timezone.utc), datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)))
        row = await self.appointment()
        self.assertEqual((row.event_id, row.status, row.date, row.start_time, row.end_time, row.calendar_id),
                         ("ghl-appointment-2", SCHEDULED, "2026-12-01", "2026-12-01 09:00:00", "2026-12-01 09:30:00",
                          "calendar"))
        patient = await self.db.get(Patients, row.pat_id)
        self.assertEqual((patient.pat_num, decode_secret(patient.contact_id)), (101, "contact-1"))
        # The dashboard: booked by the front desk, just now (the row has no entry time), not moved.
        self.assertEqual((row.booked_by, row.times_moved, row.new_patient), ("practice", 0, None))
        self.assertLess(now() - row.booked_at.replace(tzinfo=timezone.utc), timedelta(minutes=1))
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "processed")
        log = await self.sync_log(event)
        self.assertEqual((log.direction, log.sync_status, log.operation, log.apt_num),
                         (SyncDirection.OD_TO_CRM, SyncStatus.PROCESSED, "created", 700))

    async def test_an_existing_contact_is_linked_not_added_again(self):
        contact = self.ghl.add_contact("COLE", "+15550100123")
        await self.booked()
        self.assertEqual(self.ghl.contact_creates, [])
        self.assertEqual(self.ghl.creates[0].contactId, contact)

    async def test_a_family_member_on_the_same_phone_is_never_taken_for_the_patient(self):
        # Codex review #7: Ann Cole was booked under Bob Cole's contact. She gets her own (owner, 2026-12-11).
        bob = self.ghl.add_contact("Cole", "+15550100123", first_name="Bob")
        await self.booked()
        [contact] = self.ghl.contact_creates
        self.assertEqual((contact.firstName, contact.lastName, contact.phone), ("Ann", "Cole", "+15550100123"))
        [booking] = self.ghl.creates
        self.assertNotEqual(booking.contactId, bob)
        patient = await self.db.get(Patients, (await self.appointment()).pat_id)
        self.assertEqual(decode_secret(patient.contact_id), booking.contactId)
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "processed")

    async def test_the_same_name_with_another_birth_date_is_another_person(self):
        mother = self.ghl.add_contact()
        self.ghl.contacts[mother]["dateOfBirth"] = "1965-03-04T00:00:00.000Z"  # Ann Cole, the patient's mother
        await self.booked()
        self.assertEqual(len(self.ghl.contact_creates), 1)
        self.assertNotEqual(self.ghl.creates[0].contactId, mother)

    async def test_the_same_name_and_birth_date_is_linked_however_each_writes_it(self):
        contact = self.ghl.add_contact(first_name="  ANN ")
        self.ghl.contacts[contact]["dateOfBirth"] = "1990-01-01T00:00:00.000Z"
        await self.booked()
        self.assertEqual((self.ghl.contact_creates, self.ghl.creates[0].contactId), ([], contact))

    async def test_a_patient_with_no_first_name_needs_the_clinic_and_nothing_is_added(self):
        self.ghl.add_contact()
        self.od.patient_rows[101]["FName"] = " "
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        self.assertIn("contact_no_phone", await self.open_codes())
        self.assertEqual((self.ghl.searches, self.ghl.contact_creates, self.ghl.creates), ([], [], []))

    async def test_two_contacts_with_that_last_name_and_phone_need_a_person(self):
        self.ghl.add_contact()
        self.ghl.add_contact()
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        self.assertIn("contact_match", await self.open_codes())
        self.assertEqual(self.ghl.creates, [])

    async def test_a_patient_with_no_mobile_phone_needs_the_clinic_and_nothing_is_added(self):
        self.od.patient_rows[101]["WirelessPhone"] = ""
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        self.assertIn("contact_no_phone", await self.open_codes())
        self.assertEqual((self.ghl.searches, self.ghl.contact_creates, self.ghl.creates), ([], [], []))
        [alert] = [a for a in await self.alerts() if a.code == "contact_no_phone"]
        self.assertNotIn("101", alert.message)  # alerts are emailed: no record numbers
        self.assertNotIn("Cole", alert.message)

    async def test_a_chair_outside_the_map_other_clinics_rows_and_non_visits_never_join_the_line(self):
        result = await self.deliver(
            od_row(apt_num=1, chair=7), od_row(apt_num=2, clinic=2), od_row(apt_num=3, status="Planned"),
            od_row(apt_num=4, status="PtNote"),
            # Broken and already taken off the schedule before we ever saw it: no chair, no time.
            od_row(apt_num=5, status="UnschedList", chair=0, start="0001-01-01 00:00:00"),
            od_row(apt_num=6, status="UnschedList", start="0001-01-01 00:00:00"),  # no time, its chair kept
            od_row(apt_num=7, patient=None))  # nobody's appointment
        self.assertEqual((result["received"], result["queued"]), (7, 0))
        self.assertEqual(await self.practice_events(), [])

    async def test_every_status_on_the_schedule_joins_the_line(self):
        # Owner, 2026-12-08: every visit on the schedule is synced, whatever its status.
        result = await self.deliver(od_row(apt_num=1), od_row(apt_num=2, status="Complete"),
                                    od_row(apt_num=3, status="Broken"), od_row(apt_num=4, status="ASAP"))
        self.assertEqual((result["received"], result["queued"]), (4, 4))

    async def test_a_completed_visit_we_never_synced_is_created_in_ghl_as_showed(self):
        await self.deliver(od_row(status="Complete"))
        await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual((booking.appointmentStatus, booking.calendarId), ("showed", "calendar"))
        self.assertEqual(booking.startTime, datetime(2026, 12, 1, 9, tzinfo=timezone.utc))
        row = await self.appointment()
        self.assertEqual((row.status, row.previous_status, row.broken_kind), (COMPLETE, None, None))
        [event] = await self.practice_events()
        log = await self.sync_log(event)
        self.assertEqual((event.processing_status, log.operation, log.is_billable), ("processed", "created", True))

    async def test_a_missed_visit_we_never_synced_is_created_in_ghl_as_a_no_show(self):
        self.od.procedures = [{"ProcNum": 1, "PatNum": 101, "AptNum": 700, "procCode": "D9986",
                               "ProcDate": date.today().isoformat()}]
        await self.deliver(od_row(status="Broken"))
        await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual((booking.appointmentStatus, booking.calendarId), ("noshow", "calendar"))
        row = await self.appointment()
        self.assertEqual((row.status, row.previous_status, row.broken_kind), (BROKEN, None, NO_SHOW))

    async def test_a_broken_visit_without_a_code_we_never_synced_is_created_cancelled(self):
        await self.deliver(od_row(status="Broken"))
        await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual(booking.appointmentStatus, "cancelled")
        self.assertIsNone((await self.appointment()).broken_kind)  # not said yet: asked again (BreakReasonTests)

    async def test_a_new_broken_visit_goes_on_the_calendar_the_map_lists_for_broken(self):
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "calendar", "operatories": [1, 2]}],
                                         "Broken": [{"calendar_id": "broken", "operatories": [9]}]}
        await self.db.commit()
        await self.deliver(od_row(status="Broken"))  # left in its own chair, as OpenDental does
        await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual((booking.appointmentStatus, booking.calendarId), ("cancelled", "broken"))

    async def test_a_new_visit_the_chair_map_puts_on_two_calendars_needs_a_person(self):
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "insurance", "operatories": [1]},
                                                       {"calendar_id": "cash", "operatories": [1]}]}
        await self.db.commit()
        await self.deliver(od_row(status="Complete"))
        await self.run_line()
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        self.assertIn("chair_mapping", await self.open_codes())
        self.assertEqual((self.ghl.searches, self.ghl.creates), ([], []))

    async def test_a_lost_reply_never_books_a_completed_visit_twice(self):
        self.ghl.lose_reply_to_next_create = True
        await self.deliver(od_row(status="Complete"))
        await self.run_line()
        [event] = await self.practice_events()
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.appointments), 1)
        self.assertEqual((await self.reload(event)).processing_status, "processed")
        self.assertEqual((await self.appointment()).event_id, next(iter(self.ghl.appointments)))

    async def test_an_office_without_clinics_is_synced(self):
        result = await self.deliver(od_row(clinic=0))
        self.assertEqual(result["queued"], 1)

    async def test_a_lost_reply_from_ghl_never_books_it_twice(self):
        self.ghl.lose_reply_to_next_create = True
        await self.deliver(od_row())
        await self.run_line()
        [event] = await self.practice_events()
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.appointments), 1)
        self.assertEqual((await self.reload(event)).processing_status, "processed")
        self.assertEqual((await self.appointment()).event_id, next(iter(self.ghl.appointments)))

    async def test_a_second_visit_at_the_same_time_gets_its_own_ghl_appointment(self):
        await self.booked()
        await self.deliver(od_row(apt_num=701, chair=2))  # the same patient and time, the other chair
        await self.run_line()
        self.assertEqual(len(self.ghl.appointments), 2)
        self.assertNotEqual((await self.appointment(701)).event_id, (await self.appointment(700)).event_id)

    async def test_a_contact_already_linked_to_another_patient_needs_a_person(self):
        contact = self.ghl.add_contact()
        self.db.add(Patients(contact_id=encrypt_secret(contact), contact_id_hash=hash_lookup(contact),
                             Gender=encrypt_secret("Unknown"), phone=encrypt_secret(""), clinic_id=self.clinic.id,
                             pat_num=555))
        await self.db.commit()
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        self.assertIn("contact_match", await self.open_codes())
        self.assertEqual(self.ghl.creates, [])

    async def test_an_appointment_no_longer_synced_by_its_turn_is_skipped_and_not_billed(self):
        await self.deliver(od_row())
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "calendar", "operatories": [2]}]}
        await self.db.commit()
        await self.run_line()
        [event] = await self.practice_events()
        log = await self.sync_log(event)
        self.assertEqual((event.processing_status, log.operation, log.is_billable), ("processed", "skipped", False))
        self.assertEqual(self.ghl.creates, [])

    async def test_a_ghl_booking_still_settling_for_that_patient_and_time_waits(self):
        patient = Patients(contact_id=encrypt_secret("contact-x"), contact_id_hash=hash_lookup("contact-x"),
                           Gender=encrypt_secret("Unknown"), phone=encrypt_secret(""), clinic_id=self.clinic.id,
                           pat_num=101)
        self.db.add(patient)
        await self.db.commit()
        self.db.add(Appointments(clinic_id=self.clinic.id, pat_id=patient.id, AptNum=None, event_id="ghl-x",
                                 status=SCHEDULED, date="2026-12-01", start_time="2026-12-01 09:00:00",
                                 end_time="2026-12-01 09:30:00", calendar_id="calendar"))
        await self.db.commit()
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))
        self.assertEqual(self.ghl.creates, [])


class LinkedAppointmentTests(PracticeToCrmTestCase):
    async def test_a_move_updates_ghl_by_its_id_with_no_patient_search(self):
        row = await self.booked()
        searches, reads = len(self.ghl.searches), self.od.patient_reads
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        await self.run_line()
        [(event_id, body)] = self.ghl.updates
        self.assertEqual((event_id, body.appointmentStatus, body.toNotify), (row.event_id, "confirmed", True))
        self.assertEqual(body.startTime, datetime(2026, 12, 1, 11, tzinfo=timezone.utc))
        self.assertEqual((len(self.ghl.searches), self.od.patient_reads), (searches, reads))
        row = await self.appointment()
        self.assertEqual((row.start_time, row.end_time), ("2026-12-01 11:00:00", "2026-12-01 11:30:00"))
        self.assertEqual(row.times_moved, 1)  # the dashboard's "moved" count

    async def test_our_own_change_coming_back_and_a_chair_move_never_join_the_line(self):
        await self.booked()
        result = await self.deliver(od_row(), od_row(chair=2, Note="new note"))  # the same visit; chair 2 is the same calendar
        self.assertEqual(result["queued"], 0)
        self.assertEqual(len(await self.practice_events()), 1)

    async def test_a_move_to_a_cash_chair_moves_it_to_the_cash_calendar(self):
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "calendar", "operatories": [1]},
                                                       {"calendar_id": "cash", "operatories": [2]}]}
        await self.db.commit()
        await self.booked()
        await self.deliver(od_row(chair=2))
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.calendarId, "cash")

    async def test_a_missed_appointment_is_a_no_show_in_ghl(self):
        await self.booked()
        self.od.procedures = [{"ProcNum": 1, "PatNum": 101, "AptNum": 700, "procCode": "D9986",
                               "ProcDate": date.today().isoformat()}]
        await self.deliver(od_row(status="Broken"))
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "noshow")
        row = await self.appointment()
        self.assertEqual((row.status, row.previous_status, row.broken_kind), (BROKEN, SCHEDULED, NO_SHOW))

    async def test_a_break_without_a_code_is_cancelled_in_ghl(self):
        await self.booked()
        await self.deliver(od_row(status="UnschedList", chair=0, start="0001-01-01 00:00:00"))
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "cancelled")
        self.assertEqual(body.startTime, datetime(2026, 12, 1, 9, tzinfo=timezone.utc))  # it keeps its time

    async def test_a_completed_visit_shows_in_ghl_on_its_calendar(self):
        await self.booked()
        await self.deliver(od_row(status="Complete"))
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual((body.appointmentStatus, body.calendarId), ("showed", "calendar"))

    async def test_an_appointment_deleted_in_opendental_is_cancelled_in_ghl_not_deleted(self):
        row = await self.booked()
        await self.deliver({"AptNum": 700, "ClinicNum": 1}, table="AppointmentDeleted")
        await self.run_line()
        [(event_id, body)] = self.ghl.updates
        self.assertEqual((event_id, body.appointmentStatus), (row.event_id, "cancelled"))
        self.assertIn(row.event_id, self.ghl.appointments)
        # Sent again (here in OpenDental's other shape for a deleted row): already cancelled, so it stays out.
        result = await self.deliver({"ObjectNum": 700, "ObjectType": 0}, table="AppointmentDeleted")
        self.assertEqual(result["queued"], 0)

    async def test_a_booking_deleted_before_its_turn_is_never_left_confirmed_in_ghl(self):
        # Codex review #7: the clinic an appointment moved to waits to book it when OpenDental
        # deletes it, naming no clinic. Its line ends with nothing booked in GoHighLevel.
        await self.deliver(od_row())
        await self.deliver({"AptNum": 700}, table="AppointmentDeleted")
        await self.run_line()
        self.assertEqual([a for a in self.ghl.appointments.values() if a["appointmentStatus"] != "cancelled"], [])
        self.assertEqual({e.processing_status for e in await self.practice_events()} - {"processed", "superseded"},
                         set())

    async def test_a_newer_ghl_change_is_never_overwritten(self):
        row = await self.booked()
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        # Marketing moved it to 10:00 after the front desk's change reached us (its webhook is still to come).
        self.ghl.change(row.event_id, start="2026-12-01T10:00:00+00:00", end="2026-12-01T10:30:00+00:00",
                        updated=now() + timedelta(minutes=1))
        await self.run_line()
        self.assertEqual(self.ghl.updates, [])
        [_, event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        self.assertIn("changed_in_crm", await self.open_codes())

    async def test_a_ghl_that_already_shows_the_change_is_not_written_again(self):
        row = await self.booked()
        self.ghl.change(row.event_id, start="2026-12-01T11:00:00+00:00", end="2026-12-01T11:30:00+00:00")
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        await self.run_line()
        self.assertEqual(self.ghl.updates, [])
        self.assertEqual((await self.appointment()).start_time, "2026-12-01 11:00:00")

    async def test_an_older_ghl_change_is_replaced_by_the_newer_front_desk_one(self):
        row = await self.booked()
        self.ghl.change(row.event_id, start="2026-12-01T10:00:00+00:00", end="2026-12-01T10:30:00+00:00",
                        updated=now() - timedelta(hours=1))
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.startTime, datetime(2026, 12, 1, 11, tzinfo=timezone.utc))

    async def test_an_older_change_after_a_newer_one_was_synced_is_superseded(self):
        row = await self.booked()
        row.last_event_received_at = now() + timedelta(hours=1)
        await self.db.commit()
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        await self.run_line()
        [_, event] = await self.practice_events()
        self.assertEqual(event.processing_status, "superseded")
        self.assertEqual(self.ghl.updates, [])


class LostAnswerTests(PracticeToCrmTestCase):
    """A booking whose answer was lost is never made twice (Codex review, 2026-12-08). The journal
    keeps what was sent; the next try looks for that, not for the appointment as it is now, and
    takes "not listed" as not made only once CRM_NOT_DONE_AFTER has passed."""

    async def lost_booking(self, row=None):
        self.ghl.lose_reply_to_next_create = True
        await self.deliver(row or od_row())
        await self.run_line()
        [event] = await self.practice_events()
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))
        return event

    async def operation(self):
        """The booking's journal entry (not one retired as not made)."""
        return await self.db.scalar(select(ExternalOperation).where(
            ExternalOperation.action == "crm_appointment_create", ~ExternalOperation.operation_key.contains("#retired"))
            .execution_options(populate_existing=True))

    async def test_completed_before_the_retry_is_one_appointment_brought_up_to_date(self):
        event = await self.lost_booking()
        self.od.move(700, status="Complete")
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.appointments), 1)
        [(event_id, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "showed")
        row = await self.appointment()
        self.assertEqual((row.event_id, row.status), (event_id, COMPLETE))
        self.assertEqual((await self.reload(event)).processing_status, "processed")
        self.assertEqual((await self.operation()).state, "applied")

    async def test_moved_before_the_retry_is_one_appointment_moved(self):
        event = await self.lost_booking()
        self.od.move(700, start="2026-12-01 10:00:00")
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.appointments), 1)
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.startTime, datetime(2026, 12, 1, 10, tzinfo=timezone.utc))

    async def test_deleted_in_opendental_before_the_retry_is_cancelled_in_ghl(self):
        event = await self.lost_booking()
        self.od.delete(700)
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.appointments), 1)
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "cancelled")

    async def test_a_ghl_that_lists_the_booking_late_never_gets_a_second_one(self):
        self.ghl.lists_new_ones_late = True
        event = await self.lost_booking()
        await self.due_now(event)
        await self.run_line()
        event = await self.reload(event)
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))  # it looks again shortly
        self.assertEqual(len(self.ghl.creates), 1)
        self.ghl.listed_late.clear()  # GoHighLevel lists it now
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        self.assertEqual((await self.appointment()).event_id, next(iter(self.ghl.appointments)))
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_still_not_listed_after_ten_minutes_it_was_not_made_and_is_booked_once(self):
        self.ghl.time_out_next_create = True
        event = await self.lost_booking()
        self.ghl.lose_reply_to_next_create = False  # the next booking is answered
        self.assertEqual(self.ghl.appointments, {})
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(((await self.reload(event)).processing_status, self.ghl.appointments), ("waiting", {}))
        operation = await self.operation()
        operation.created_at = now() - CRM_NOT_DONE_AFTER - timedelta(minutes=1)
        await self.db.commit()
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.appointments), 1)
        self.assertEqual((await self.appointment()).event_id, next(iter(self.ghl.appointments)))
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_a_worker_that_stopped_before_saving_the_link_never_books_again(self):
        with patch.object(crm_appointment_service, "_new_row", side_effect=RuntimeError("the worker stopped")):
            await self.deliver(od_row())
            await self.run_line()
        [event] = await self.practice_events()
        self.assertEqual((await self.operation()).state, "succeeded")  # GoHighLevel answered; no row was saved
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        self.assertEqual((await self.appointment()).event_id, next(iter(self.ghl.appointments)))
        self.assertEqual((await self.operation()).state, "applied")

    async def test_a_lost_cancelled_booking_leaves_our_row_and_ghl_agreeing(self):
        event = await self.lost_booking(od_row(status="Broken"))  # no break code yet: cancelled
        self.od.procedures = [{"ProcNum": 1, "PatNum": 101, "AptNum": 700, "procCode": "D9986",
                               "ProcDate": date.today().isoformat()}]
        await self.due_now(event)
        await self.run_line()
        row = await self.appointment()
        self.assertEqual(self.ghl.appointments[row.event_id]["appointmentStatus"], "cancelled")
        self.assertEqual(row.broken_kind, CANCELLED)  # the same as GoHighLevel, never no-show beside it

    async def test_a_booking_ghl_refused_is_booked_once_the_clinic_sets_it_right(self):
        # Codex review #5: a "no" was kept as "maybe made", so the retry waited for a check.
        self.ghl.refuse_next_create = True
        await self.deliver(od_row())
        await self.run_line()
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        self.assertIn("crm_refused", await self.open_codes())
        self.assertIsNone(await self.operation())  # nothing left open in the journal
        await self.due_now(event)  # the clinic fixed the calendar; the retry comes
        await self.run_line()
        self.assertEqual(((await self.reload(event)).processing_status, len(self.ghl.creates)), ("processed", 1))

    async def test_an_answered_booking_is_closed_in_the_journal(self):
        await self.booked()
        self.assertEqual((await self.operation()).state, "applied")  # saved with our row: nothing left open

    async def test_a_booking_changed_in_ghl_since_is_still_found(self):
        event = await self.lost_booking()
        [made] = self.ghl.appointments
        self.ghl.change(made, status="cancelled")  # cancelled in GoHighLevel before the retry
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        self.assertEqual((await self.appointment()).event_id, made)

    async def test_the_contacts_other_ghl_appointments_are_never_taken_for_it(self):
        await self.booked(od_row(apt_num=701, chair=2))  # hers at that time too, linked
        other_visit = await self.appointment(701)
        self.ghl.lose_reply_to_next_create = True
        await self.deliver(od_row())
        await self.run_line()
        [made] = [a for ref, a in self.ghl.appointments.items() if ref != other_visit.event_id]
        longer = datetime.fromisoformat(made["endTime"]) + timedelta(minutes=30)
        for ref, differs in (("ghl-other-calendar", {"calendarId": "cash"}),
                             ("ghl-longer", {"endTime": longer.isoformat()}),
                             ("ghl-deleted", {"deleted": True})):
            self.ghl.appointments[ref] = {**made, "id": ref, **differs}
        [event] = [e for e in await self.practice_events() if e.processing_status == "waiting"]
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 2)  # the other visit's, and this one's once
        self.assertEqual((await self.appointment()).event_id, made["id"])
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_a_link_removed_by_hand_never_books_it_again(self):
        await self.db.delete(await self.booked())  # someone deleted our row in the database
        await self.db.commit()
        await self.deliver(od_row(start="2026-12-01 10:00:00"))  # then the front desk moves it
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        [_, event] = await self.practice_events()
        self.assertEqual(event.processing_status, "waiting")
        self.assertIn("outcome_unclear", await self.open_codes())

    async def test_two_unlinked_ghl_appointments_at_that_time_need_a_person(self):
        event = await self.lost_booking()
        [made] = self.ghl.appointments.values()
        self.ghl.appointments["ghl-extra"] = {**made, "id": "ghl-extra"}  # someone else booked it there too
        await self.due_now(event)
        await self.run_line()
        self.assertEqual((await self.reload(event)).processing_status, "needs_attention")
        self.assertIn("crm_duplicates", await self.open_codes())
        self.assertEqual(len(self.ghl.creates), 1)

    # Not where it was sent is not proof it was never made (Codex review, 2026-12-08).

    async def ten_minutes_on(self):
        """Every unsettled call was sent more than CRM_NOT_DONE_AFTER ago."""
        for operation in (await self.db.scalars(select(ExternalOperation).where(
                ExternalOperation.state.in_(["in_flight", "uncertain"])))).all():
            operation.created_at = now() - CRM_NOT_DONE_AFTER - timedelta(minutes=1)
        await self.db.commit()

    async def settle_by_hand(self, *, happened, **fields):
        """A person settles the booking with tools.stuck_operations."""
        return await reconciliation_service.resolve(self.db, (await self.operation()).id, happened=happened,
                                                    resolved_by="ops@fumisync.test", note="checked GoHighLevel",
                                                    fields=fields)

    async def test_moved_in_ghl_before_it_was_looked_for_needs_a_person_never_a_second_booking(self):
        event = await self.lost_booking()
        [made] = self.ghl.appointments
        self.ghl.change(made, start="2026-12-01T11:00:00+00:00", end="2026-12-01T11:30:00+00:00")  # staff moved it
        await self.ten_minutes_on()
        await self.due_now(event)
        await self.run_line()
        self.assertEqual((len(self.ghl.creates), (await self.reload(event)).processing_status), (1, "waiting"))
        [alert] = [a for a in await self.alerts() if a.code == "outcome_unclear"]
        self.assertIn("Check GoHighLevel with tools.stuck_operations", alert.message)
        self.assertIn("Staff may have moved it there", alert.message)
        await self.settle_by_hand(happened=True, appointment_ref=made)
        await self.due_now(await self.reload(event))
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        self.assertEqual((await self.appointment()).event_id, made)
        # OpenDental still shows what was booked: nothing is sent, and the staff's move stands
        # (GoHighLevel's own workflow takes it to OpenDental).
        self.assertEqual(self.ghl.updates, [])
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_deleted_in_ghl_before_it_was_looked_for_is_never_booked_again_unseen(self):
        event = await self.lost_booking()
        [made] = self.ghl.appointments
        self.ghl.appointments[made]["deleted"] = True
        await self.ten_minutes_on()
        await self.due_now(event)
        await self.run_line()
        self.assertEqual((len(self.ghl.creates), (await self.reload(event)).processing_status), (1, "waiting"))
        self.assertIn("outcome_unclear", await self.open_codes())

    async def test_the_contacts_older_or_linked_ghl_appointments_do_not_stop_a_booking_never_made(self):
        await self.booked(od_row(apt_num=701, chair=2))  # hers too, booked by FumiSync just now: linked
        [contact] = self.ghl.contacts
        self.ghl.book_by_hand(contact, start="2026-11-20T09:00:00+00:00", end="2026-11-20T09:30:00+00:00",
                              added=now() - timedelta(days=30))  # booked in GoHighLevel long before
        self.ghl.time_out_next_create = True
        await self.deliver(od_row())
        await self.run_line()
        [event] = [e for e in await self.practice_events() if e.processing_status == "waiting"]
        await self.ten_minutes_on()
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 2)  # the other visit's, and this one's once, now
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_one_ghl_does_not_say_when_it_was_added_is_left_to_a_person_who_can_say_not_made(self):
        contact = self.ghl.add_contact()
        self.ghl.book_by_hand(contact, start="2026-11-20T09:00:00+00:00", end="2026-11-20T09:30:00+00:00", added=None)
        self.ghl.time_out_next_create = True
        event = await self.lost_booking()
        self.ghl.lose_reply_to_next_create = False
        await self.ten_minutes_on()
        await self.due_now(event)
        await self.run_line()
        self.assertEqual((len(self.ghl.creates), (await self.reload(event)).processing_status), (0, "waiting"))
        await self.settle_by_hand(happened=False)
        await self.due_now(await self.reload(event))
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        self.assertEqual((await self.reload(event)).processing_status, "processed")


class LostContactTests(PracticeToCrmTestCase):
    """A contact whose answer was lost is never added twice (Codex review, 2026-12-08). The journal
    keeps what was sent; the next try looks for that before anything else, and takes "not listed"
    as not added only once CRM_NOT_DONE_AFTER has passed."""

    async def operation(self):
        return await self.db.scalar(select(ExternalOperation).where(
            ExternalOperation.action == "crm_contact_create", ~ExternalOperation.operation_key.contains("#retired"))
            .execution_options(populate_existing=True))

    async def lost_contact(self):
        await self.deliver(od_row())
        await self.run_line()
        [event] = await self.practice_events()
        self.assertEqual((event.processing_status, event.attempt_count, self.ghl.creates), ("waiting", 0, []))
        return event

    async def test_a_ghl_that_lists_the_contact_late_never_gets_a_second_one(self):
        self.ghl.lose_reply_to_next_contact = self.ghl.lists_new_contacts_late = True
        event = await self.lost_contact()
        await self.due_now(event)
        await self.run_line()
        event = await self.reload(event)
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))  # it looks again shortly
        self.assertEqual(len(self.ghl.contact_creates), 1)
        self.ghl.contacts_listed_late.clear()  # GoHighLevel lists it now
        await self.due_now(event)
        await self.run_line()
        [contact] = self.ghl.contacts
        self.assertEqual((len(self.ghl.contact_creates), self.ghl.creates[0].contactId), (1, contact))
        self.assertEqual((await self.reload(event)).processing_status, "processed")
        operation = await self.operation()
        self.assertEqual((operation.state, operation.request_encrypted), ("applied", None))  # details not kept

    async def test_still_not_listed_after_ten_minutes_it_was_not_added_and_is_added_once(self):
        self.ghl.time_out_next_contact = True
        event = await self.lost_contact()
        self.assertEqual(self.ghl.contacts, {})
        await self.due_now(event)
        await self.run_line()
        self.assertEqual(((await self.reload(event)).processing_status, self.ghl.contacts), ("waiting", {}))
        operation = await self.operation()
        operation.created_at = now() - CRM_NOT_DONE_AFTER - timedelta(minutes=1)
        await self.db.commit()
        await self.due_now(event)
        await self.run_line()
        self.assertEqual((len(self.ghl.contact_creates), len(self.ghl.creates)), (1, 1))
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_a_lost_answer_finds_the_contact_it_added_not_a_family_member_on_that_phone(self):
        bob = self.ghl.add_contact(first_name="Bob")
        self.ghl.lose_reply_to_next_contact = True
        event = await self.lost_contact()
        await self.due_now(event)
        await self.run_line()
        [ann] = [ref for ref in self.ghl.contacts if ref != bob]
        self.assertEqual((len(self.ghl.contact_creates), self.ghl.creates[0].contactId), (1, ann))
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_a_phone_corrected_since_still_finds_the_contact_that_was_added(self):
        self.ghl.lose_reply_to_next_contact = True
        event = await self.lost_contact()
        self.od.patient_rows[101]["WirelessPhone"] = "(555) 010-0199"  # corrected in OpenDental since
        await self.due_now(event)
        await self.run_line()
        [contact] = self.ghl.contacts
        self.assertEqual((len(self.ghl.contact_creates), self.ghl.creates[0].contactId), (1, contact))

    async def test_a_worker_that_stopped_before_linking_the_contact_never_adds_it_again(self):
        with patch.object(contact_creation, "encrypt_secret", side_effect=RuntimeError("the worker stopped")):
            await self.deliver(od_row())
            await self.run_line()
        self.assertEqual((await self.operation()).state, "succeeded")  # GoHighLevel answered; no link was saved
        # Only the journal's answer can find it now: GoHighLevel's search does not list it yet, and
        # the phone was corrected in OpenDental since.
        self.ghl.contacts_listed_late.update(self.ghl.contacts)
        self.od.patient_rows[101]["WirelessPhone"] = "(555) 010-0199"
        [event] = await self.practice_events()
        await self.due_now(event)
        await self.run_line()
        self.assertEqual((len(self.ghl.contact_creates), len(self.ghl.creates)), (1, 1))
        self.assertEqual(self.ghl.creates[0].contactId, next(iter(self.ghl.contacts)))
        self.assertEqual((await self.operation()).state, "applied")


class OlderChangeOpenTests(PracticeToCrmTestCase):
    """A change to an appointment whose older change is still open always joins the line, so the
    newest wins even when it looks like nothing to do (Codex review, 2026-12-08)."""

    def test_closed_means_what_the_line_calls_done(self):
        self.assertEqual(set(crm_appointment_service._CLOSED), set(line.DONE))

    async def test_a_move_undone_before_the_line_ran_leaves_ghl_where_opendental_is(self):
        await self.booked()  # 09:00 in both
        moved = await self.deliver(od_row(start="2026-12-01 10:00:00"))
        back = await self.deliver(od_row(start="2026-12-01 09:00:00"))  # before the line ran (it was held up)
        self.assertEqual((moved["queued"], back["queued"]), (1, 1))
        await self.run_line()
        shown = self.ghl.appointments[(await self.appointment()).event_id]
        self.assertEqual(shown["startTime"], datetime(2026, 12, 1, 9, tzinfo=timezone.utc).isoformat())
        self.assertEqual((await self.appointment()).start_time, "2026-12-01 09:00:00")

    async def test_a_new_one_deleted_before_its_turn_is_cancelled_in_ghl_not_left_booked(self):
        await self.deliver(od_row())
        result = await self.deliver({"AptNum": 700, "ClinicNum": 1}, table="AppointmentDeleted")
        self.assertEqual(result["queued"], 1)
        await self.run_line()
        [made] = self.ghl.appointments.values()
        self.assertEqual(made["appointmentStatus"], "cancelled")

    async def test_with_nothing_open_our_own_change_coming_back_still_stays_out(self):
        await self.booked()
        result = await self.deliver(od_row())  # the same row again: nothing open, nothing to do
        self.assertEqual(result["queued"], 0)

    async def test_another_clinics_open_change_does_not_count(self):
        await self.booked()
        other = RegisteredClinics(
            id=uuid4(), crm_type="ghl", clinic_name="Harbour", clinic_number=1, clinic_timezone="UTC",
            integrations=connections(), owner_id=self.owner.id,
            operatory_calendar_map=self.clinic.operatory_calendar_map)
        other.connection("practice").first_load_done_at = now() - timedelta(days=1)
        self.db.add(other)
        await self.db.commit()
        reader = OpenDentalEvents()
        events = reader.read_events(headers={"Authorization": "key", "Event-Type": "WatchTable: Appointment"},
                                    body=[od_row(start="2026-12-01 10:00:00")])
        with patch.object(line_queue, "queue_clinic", AsyncMock()):
            theirs = await accept_practice_changes(self.db, other, events=events, reader=reader)
        self.assertEqual(theirs["queued"], 1)  # their appointment 700, waiting in their line
        result = await self.deliver(od_row())  # ours again: still nothing to do
        self.assertEqual(result["queued"], 0)


class TriedBeforeTests(PracticeToCrmTestCase):
    """A change tried before (it waited, was retried or resent) goes by what OpenDental shows now,
    never by its saved copy: a resend never puts an old time or status back in GoHighLevel."""

    async def died(self, event):
        """Its retries ran out: it waits in the dead queue."""
        event.processing_status, event.attempt_count = "dead", 6
        await self.db.commit()

    async def resend(self):
        return await line.replay_dead_events(self.db, by="Funmi", clinic_id=self.clinic.id)

    async def test_a_booking_that_died_is_replaced_by_the_completed_visit_and_cannot_be_resent(self):
        # The owner's example: the booking died, then the visit was completed in OpenDental.
        await self.deliver(od_row())
        [booked] = await self.practice_events()
        await self.died(booked)
        await self.deliver(od_row(status="Complete"))
        await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual(booking.appointmentStatus, "showed")
        self.assertEqual((await self.reload(booked)).processing_status, "superseded")
        self.assertEqual(await self.resend(), 0)  # nothing left in the dead queue
        await self.run_line()
        self.assertEqual((len(self.ghl.creates), self.ghl.updates), (1, []))

    async def test_a_resent_booking_is_created_as_opendental_shows_it_now(self):
        await self.deliver(od_row())
        [booked] = await self.practice_events()
        await self.died(booked)
        self.od.move(700, status="Complete")  # its change never reached us (the clinic was switched off)
        self.assertEqual(await self.resend(), 1)
        await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual(booking.appointmentStatus, "showed")
        self.assertEqual((await self.appointment()).status, COMPLETE)

    async def test_a_move_undone_after_its_change_died_closes_the_dead_one(self):
        await self.booked()  # 09:00 in GoHighLevel
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        [_, moved] = await self.practice_events()
        await self.died(moved)
        result = await self.deliver(od_row(start="2026-12-01 09:00:00"))  # moved back
        self.assertEqual(result["queued"], 1)  # joins, though GoHighLevel already shows it: 11:00 is still open
        await self.run_line()
        self.assertEqual(self.ghl.updates, [])
        self.assertEqual((await self.reload(moved)).processing_status, "superseded")
        self.assertEqual(await self.resend(), 0)

    async def test_a_resent_move_undone_while_its_webhook_never_came_sends_nothing(self):
        await self.booked()  # 09:00 in GoHighLevel
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        [_, moved] = await self.practice_events()
        await self.died(moved)
        self.od.move(700, start="2026-12-01 09:00:00")  # moved back while the clinic was switched off
        self.assertEqual(await self.resend(), 1)
        await self.run_line()
        self.assertEqual(self.ghl.updates, [])
        moved = await self.reload(moved)
        self.assertEqual((moved.processing_status, (await self.sync_log(moved)).operation), ("processed", "unchanged"))
        self.assertEqual((await self.appointment()).start_time, "2026-12-01 09:00:00")

    async def test_a_resent_change_to_an_appointment_deleted_since_cancels_it(self):
        row = await self.booked()
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        [_, moved] = await self.practice_events()
        await self.died(moved)
        self.od.delete(700)  # its delete never reached us
        await self.resend()
        await self.run_line()
        [(event_id, body)] = self.ghl.updates
        self.assertEqual((event_id, body.appointmentStatus), (row.event_id, "cancelled"))
        self.assertEqual(body.startTime, datetime(2026, 12, 1, 9, tzinfo=timezone.utc))  # never the dead 11:00

    async def test_a_retry_goes_by_what_opendental_shows_by_then(self):
        await self.booked()
        self.ghl.down = True
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        await self.run_line()
        [_, moved] = await self.practice_events()
        self.assertEqual((await self.reload(moved)).processing_status, "waiting")
        self.od.move(700, start="2026-12-01 14:00:00")  # changed again meanwhile
        self.ghl.down = False
        await self.due_now(moved)
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.startTime, datetime(2026, 12, 1, 14, tzinfo=timezone.utc))

    async def test_a_first_try_goes_by_the_webhooks_copy_without_reading_opendental_again(self):
        await self.deliver(od_row())
        self.od.move(700, start="2026-12-01 11:00:00")  # its own webhook brings this one next
        reads = AsyncMock(side_effect=self.od.get_appointment)
        with patch.object(self.od, "get_appointment", reads):
            await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual(booking.startTime, datetime(2026, 12, 1, 9, tzinfo=timezone.utc))
        reads.assert_not_awaited()

    async def test_opendental_down_when_a_resent_change_reads_it_makes_it_wait_unspent(self):
        await self.booked()
        await self.deliver(od_row(start="2026-12-01 11:00:00"))
        [_, moved] = await self.practice_events()
        await self.died(moved)
        await self.resend()
        self.od.down = True
        await self.run_line()
        moved = await self.reload(moved)
        self.assertEqual((moved.processing_status, moved.attempt_count), ("waiting", 0))
        self.assertEqual(self.ghl.updates, [])


class CrmTroubleTests(PracticeToCrmTestCase):
    async def test_ghl_down_makes_the_change_wait_without_retries_or_pausing_opendental(self):
        self.ghl.down = True
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))
        self.assertGreater(line.as_utc(event.next_attempt_at), now() + timedelta(minutes=4))
        clinic = await self.fresh_clinic()
        self.assertIsNone(clinic.sync_paused_until)  # the clinic's other changes carry on
        self.assertEqual((await self.sync_log(event)).failure_source, SyncFailureSource.CRM)
        self.ghl.down = False
        await self.due_now(event)
        await self.run_line()
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_a_change_that_needed_nothing_from_opendental_leaves_its_alerts_open(self):
        row = await self.booked()
        clinic = await self.fresh_clinic()
        await line.sync_alerts.raise_alert(self.db, clinic, audience=line.sync_alerts.CLINIC,
                                           code=line.PRACTICE_UNREACHABLE, message="OpenDental is down", subject="clinic")
        await self.deliver(od_row(start="2026-12-01 11:00:00"))  # a move: nothing is asked of OpenDental
        await self.run_line()
        self.assertEqual(len(self.ghl.updates), 1)
        self.assertIn(line.PRACTICE_UNREACHABLE, await self.open_codes())

    async def test_ghls_breaker_open_is_ghl_down_not_opendental_down(self):
        self.ghl.breaker_open = True
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual((event.processing_status, event.attempt_count), ("waiting", 0))
        clinic = await self.fresh_clinic()
        self.assertIsNone(clinic.sync_paused_until)
        self.assertEqual((await self.sync_log(event)).failure_source, SyncFailureSource.CRM)

    async def test_a_rejected_ghl_key_needs_the_clinic_and_never_pauses_opendental(self):
        self.ghl.keys_rejected = True
        await self.booked()
        [event] = await self.practice_events()
        self.assertEqual(event.processing_status, "needs_attention")
        codes = await self.open_codes()
        self.assertIn("crm_credentials", codes)
        self.assertNotIn("practice_credentials", codes)


class BothWaysTests(PracticeToCrmTestCase):
    async def test_ghls_echo_of_our_booking_changes_nothing_in_opendental(self):
        row = await self.booked()
        payload = {"event_id": row.event_id, "contact_id": "contact-1", "first_name": "Ann", "last_name": "Cole",
                   "BirthDate": "1990-01-01", "Gender": "Female", "Date": "2026-12-01", "start_time": "09:00",
                   "end_time": "09:30", "status": "confirmed", "calendar_id": "calendar", "commslog": "",
                   "pop_up": "", "Note": "", "Notes": None, "WirelessPhone": "+15550100123", "Email": None}
        echo = InboundEvent(clinic_id=self.clinic.id, crm_type="ghl", event_id=row.event_id,
                            contact_id=encrypt_secret("contact-1"), payload=encrypt_json_secret(payload),
                            processing_status="queued", received_at=now() + timedelta(seconds=1))
        self.db.add(echo)
        await self.db.commit()
        await self.run_line()
        self.assertEqual((await self.reload(echo)).processing_status, "processed")
        self.assertEqual((self.od.creates, self.od.updates, self.od.searches), ([], [], 0))

    async def test_a_ghl_workflow_sending_ghls_own_words_books_opendentals(self):
        event = await self.event("Ann", "Cole", "09:00")
        payload = {**decode_json_secret(event.payload), "status": "confirmed"}
        event.payload = encrypt_json_secret(payload)
        await self.db.commit()
        await self.run_line()
        [created] = self.od.creates
        self.assertEqual(created["AptStatus"], "Scheduled")


class PatientChangedTests(PracticeToCrmTestCase):
    """Codex review, 2026-12-09: OpenDental shows an appointment under another patient (two patient
    records merged move them). FumiSync never moves a booking from one patient to another: the CRM
    booking of the person it was made for is left alone, and a person settles it."""

    async def test_a_change_naming_another_patient_leaves_the_crm_booking_alone(self):
        row = await self.booked()  # Mr. Cole's, patient 101
        await self.deliver(od_row(patient=202, start="2026-12-01 11:00:00"))
        await self.run_line()
        self.assertEqual(self.ghl.updates, [])
        [_, changed] = await self.practice_events()
        self.assertEqual(changed.processing_status, "needs_attention")
        [alert] = [alert for alert in await self.alerts() if alert.code == "patient_changed"]
        self.assertIn("never moves an appointment from one patient to another", alert.message)
        after = await self.appointment()
        self.assertEqual((after.pat_id, after.start_time), (row.pat_id, "2026-12-01 09:00:00"))

    async def test_a_merge_that_keeps_the_time_still_joins_the_line_and_is_flagged(self):
        await self.booked()
        result = await self.deliver(od_row(patient=202))  # the same visit, now under another patient
        self.assertEqual(result["queued"], 1)
        await self.run_line()
        self.assertIn("patient_changed", await self.open_codes())
        self.assertEqual(self.ghl.updates, [])

    async def test_the_same_patient_is_synced_as_before(self):
        await self.booked()
        await self.deliver(od_row(patient=101, start="2026-12-01 11:00:00"))
        await self.run_line()
        self.assertEqual(len(self.ghl.updates), 1)
        self.assertNotIn("patient_changed", await self.open_codes())

    async def test_a_booking_whose_patient_number_is_not_kept_is_synced_as_before(self):
        row = await self.booked()
        patient = await self.db.get(Patients, row.pat_id)
        patient.pat_num = None  # unknown: nothing to compare with
        await self.db.commit()
        await self.deliver(od_row(patient=202, start="2026-12-01 11:00:00"))
        await self.run_line()
        self.assertEqual(len(self.ghl.updates), 1)

    async def test_a_change_that_names_no_patient_is_not_taken_for_another_one(self):
        await self.booked()
        moved = od_row(start="2026-12-01 11:00:00")
        del moved["PatNum"]
        await self.deliver(moved)
        await self.run_line()
        self.assertNotIn("patient_changed", await self.open_codes())

    async def test_a_deletion_still_cancels_whoever_it_was_booked_for(self):
        await self.booked()
        await self.deliver({"AptNum": 700, "ClinicNum": 1}, table="AppointmentDeleted")
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "cancelled")


class WaitedTests(PracticeToCrmTestCase):
    """Codex review, 2026-12-09: a change's saved copy is used only while it is fresh. One that
    waited (the clinic switched off and on, the line held up) goes by what OpenDental shows now."""

    def count_reads(self):
        reads, read = [], self.od.get_appointment

        async def counted(Aptnum):
            reads.append(Aptnum)
            return await read(Aptnum)
        self.od.get_appointment = counted
        return reads

    async def waiting(self):
        await self.deliver(od_row())  # Mr. Cole's 09:00 booking, still waiting its turn
        [event] = await self.practice_events()
        return event

    async def test_a_change_that_waited_while_the_clinic_was_off_books_what_opendental_shows_now(self):
        event = await self.waiting()
        clinic = await self.fresh_clinic()
        clinic.is_disabled, clinic.disabled_at = True, event.received_at + timedelta(seconds=1)
        await self.db.commit()
        self.od.move(700, start="2026-12-01 11:00:00")  # its webhook was dropped at the door: switched off
        clinic.is_disabled = False  # switched on again; disabled_at kept
        await self.db.commit()
        await self.run_line()
        [booking] = self.ghl.creates
        self.assertEqual(booking.startTime, datetime(2026, 12, 1, 11, tzinfo=timezone.utc))
        self.assertEqual((await self.appointment()).start_time, "2026-12-01 11:00:00")

    async def test_a_change_older_than_fresh_for_is_read_again(self):
        event = await self.waiting()
        event.received_at = now() - line.FRESH_FOR - timedelta(minutes=1)  # the line was held up
        await self.db.commit()
        self.od.move(700, start="2026-12-01 11:00:00")
        reads = self.count_reads()
        await self.run_line()
        self.assertEqual(reads, [700])
        [booking] = self.ghl.creates
        self.assertEqual(booking.startTime, datetime(2026, 12, 1, 11, tzinfo=timezone.utc))

    async def test_a_fresh_change_goes_by_its_saved_copy(self):
        await self.waiting()
        reads = self.count_reads()
        await self.run_line()
        self.assertEqual(reads, [])  # no second read of what OpenDental sent moments ago
        [booking] = self.ghl.creates
        self.assertEqual(booking.startTime, datetime(2026, 12, 1, 9, tzinfo=timezone.utc))

    async def test_a_switch_off_before_it_arrived_does_not_count(self):
        clinic = await self.fresh_clinic()
        clinic.disabled_at = now() - timedelta(days=3)  # switched off and on again long ago
        await self.db.commit()
        await self.waiting()
        reads = self.count_reads()
        await self.run_line()
        self.assertEqual(reads, [])


class MovedToAnotherClinicTests(PracticeToCrmTestCase):
    """Codex review #4, 2026-12-09: one OpenDental database holds several clinics. A visit moved to
    another clinic left this clinic's schedule: its GoHighLevel booking here is cancelled (the
    other clinic books its own), so the visit is never booked in two clinics' CRMs at once."""

    async def test_a_visit_moved_to_another_clinic_is_cancelled_in_this_clinics_ghl(self):
        row = await self.booked()  # clinic 1's
        result = await self.deliver(od_row(clinic=2))  # moved to clinic 2's chair
        self.assertEqual(result["queued"], 1)
        await self.run_line()
        [(event_id, body)] = self.ghl.updates
        self.assertEqual((event_id, body.appointmentStatus), (row.event_id, "cancelled"))
        self.assertEqual((await self.appointment()).status, BROKEN)

    async def test_its_later_changes_in_the_other_clinic_are_not_this_clinics(self):
        await self.booked()
        await self.deliver(od_row(clinic=2))
        await self.run_line()
        self.ghl.updates.clear()
        result = await self.deliver(od_row(clinic=2, start="2026-12-01 11:00:00"))  # moved again, there
        self.assertEqual(result["queued"], 0)

    async def test_moved_back_it_is_booked_here_again(self):
        await self.booked()
        await self.deliver(od_row(clinic=2))
        await self.run_line()
        await self.deliver(od_row(clinic=1, Note="back"))
        await self.run_line()
        [_, (_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "confirmed")

    async def test_a_visit_moved_before_its_first_sync_is_still_taken_as_gone(self):
        # Codex review #5, 2026-12-09: booked here, then moved to clinic 2 before the line made its
        # first sync. No logbook row yet, but its change waits in this clinic's line: the booking it
        # is about to make must not stay active here.
        await self.deliver(od_row())
        result = await self.deliver(od_row(clinic=2))
        self.assertEqual(result["queued"], 1)
        await self.run_line()
        [(event_id, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "cancelled")
        self.assertEqual((await self.appointment()).status, BROKEN)

    async def test_another_clinics_visit_never_ours_is_not_taken(self):
        await self.booked()
        self.assertEqual((await self.deliver(od_row(apt_num=701, clinic=2)))["queued"], 0)

    async def test_a_change_that_waited_sees_the_move_in_what_opendental_shows_now(self):
        row = await self.booked()
        await self.deliver(od_row(start="2026-12-01 10:00:00"))  # a move here, waiting its turn
        _, shown = self.od.find(700)
        shown["ClinicNum"] = 2  # since moved to clinic 2; that webhook went to clinic 2
        with patch.object(line, "FRESH_FOR", timedelta(seconds=-1)):  # it waited: read again
            await self.run_line()
        [(event_id, body)] = self.ghl.updates
        self.assertEqual((event_id, body.appointmentStatus), (row.event_id, "cancelled"))


class LeftTheScheduleTests(PracticeToCrmTestCase):
    """Codex review #5, 2026-12-09: a visit already in GoHighLevel that OpenDental now shows as not
    a visit (Planned, a patient note) left the schedule: cancelled, as for a deletion. One never
    synced stays out, as before."""

    async def test_a_synced_visit_made_planned_is_cancelled_in_ghl(self):
        for apt_num, status in ((800, "Planned"), (801, "PtNote")):
            with self.subTest(status=status):
                await self.booked(od_row(apt_num=apt_num))
                row = await self.appointment(apt_num)
                result = await self.deliver(od_row(apt_num=apt_num, status=status))
                self.assertEqual(result["queued"], 1)
                await self.run_line()
                (event_id, body) = self.ghl.updates[-1]
                self.assertEqual((event_id, body.appointmentStatus), (row.event_id, "cancelled"))
                self.assertEqual((await self.appointment(row.AptNum)).status, BROKEN)

    async def test_a_planned_appointment_never_synced_stays_out(self):
        self.assertEqual((await self.deliver(od_row(status="Planned")))["queued"], 0)
        self.assertEqual(self.ghl.creates, [])

    async def test_one_already_cancelled_is_left_alone(self):
        await self.booked()
        await self.deliver(od_row(status="Broken"))
        await self.run_line()
        self.assertEqual((await self.deliver(od_row(status="Planned")))["queued"], 0)


class CrmChangeWaitedTests(PracticeToCrmTestCase):
    """Codex review, 2026-12-09, the CRM's side: while a clinic is switched off, the CRM's webhook
    is turned away too. A CRM change saved before the switch-off goes by what the CRM shows now,
    so an old time is never booked in OpenDental after the CRM moved it again."""

    def in_ghl(self, event_id, *, start="11:00", end="11:30", status="confirmed", contact="contact-Cole",
               calendar="calendar", **more):
        """The appointment as GoHighLevel shows it now (changed while the clinic was off)."""
        self.ghl.appointments[event_id] = {
            "id": event_id, "calendarId": calendar, "contactId": contact, "appointmentStatus": status,
            "startTime": f"2026-12-01T{start}:00+00:00", "endTime": f"2026-12-01T{end}:00+00:00",
            "dateUpdated": now().isoformat(), **more}

    async def waiting_move(self, row, start="10:00"):
        """GoHighLevel's move of a synced appointment, saved before the clinic was switched off."""
        end = f"{start[:3]}30"
        payload = {"event_id": row.event_id, "contact_id": "contact-1", "first_name": "Ann", "last_name": "Cole",
                   "BirthDate": "1990-01-01", "Gender": "Female", "Date": "2026-12-01", "start_time": start,
                   "end_time": end, "status": "confirmed", "calendar_id": "calendar", "commslog": "",
                   "pop_up": "", "Note": "", "Notes": None, "WirelessPhone": "+15550100123", "Email": None}
        self.db.add(InboundEvent(clinic_id=self.clinic.id, crm_type="ghl", event_id=row.event_id,
                                 contact_id=encrypt_secret("contact-1"), payload=encrypt_json_secret(payload),
                                 processing_status="queued", received_at=now() + timedelta(seconds=1)))
        await self.db.commit()

    async def switched_off_and_on(self, at=None):
        clinic = await self.fresh_clinic()
        clinic.disabled_at = at or now() - timedelta(minutes=1)  # switched on again; disabled_at kept
        await self.db.commit()

    def count_reads(self):
        reads, read = [], self.ghl.get_appointment

        async def counted(event_id):
            reads.append(event_id)
            return await read(event_id)
        self.ghl.get_appointment = counted
        return reads

    async def test_a_new_booking_that_waited_while_the_clinic_was_off_books_what_ghl_shows_now(self):
        event = await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        self.in_ghl("ghl-new", start="11:00", end="11:30")
        await self.switched_off_and_on()
        await self.run_line()
        [created] = self.od.creates
        self.assertTrue(str(created["AptDateTime"]).startswith("2026-12-01 11:00"), created["AptDateTime"])
        self.assertEqual((await self.reload(event)).processing_status, "processed")

    async def test_a_move_that_waited_goes_where_ghl_shows_it_now(self):
        row = await self.booked()  # OpenDental's 09:00, in GoHighLevel too
        await self.waiting_move(row, "10:00")
        self.ghl.change(row.event_id, start="2026-12-01T11:00:00+00:00", end="2026-12-01T11:30:00+00:00")
        await self.switched_off_and_on(at=now() + timedelta(seconds=2))
        await self.run_line()
        [(_, sent)] = self.od.updates
        self.assertTrue(str(sent.AptDateTime).startswith("2026-12-01 11:00"), sent.AptDateTime)
        self.assertEqual((await self.appointment()).start_time, "2026-12-01 11:00:00")

    async def test_a_no_show_marked_meanwhile_reaches_opendental_as_one(self):
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "calendar", "operatories": [1, 2]}],
                                         "Broken": [{"calendar_id": "calendar", "operatories": [1]}]}
        await self.db.commit()
        row = await self.booked()
        await self.waiting_move(row, "10:00")
        self.ghl.change(row.event_id, status="noshow")  # still 09:00, now a no-show
        await self.switched_off_and_on(at=now() + timedelta(seconds=2))
        await self.run_line()
        [(_, sent)] = self.od.updates
        self.assertEqual((sent.AptStatus, str(sent.AptDateTime)[:16]), ("Broken", "2026-12-01 09:00"))
        after = await self.appointment()
        self.assertEqual((after.status, after.broken_kind), ("Broken", NO_SHOW))

    async def test_a_calendar_change_meanwhile_books_in_that_calendars_chair(self):
        clinic = await self.fresh_clinic()
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "calendar", "operatories": [1]},
                                                       {"calendar_id": "cash", "operatories": [2]}]}
        await self.db.commit()
        await self.event("Ann", "Cole", "09:00", appointment="ghl-new")  # sent for "calendar"
        self.in_ghl("ghl-new", start="09:00", end="09:30", calendar="cash")
        await self.switched_off_and_on()
        await self.run_line()
        self.assertEqual([appointment["AptNum"] for appointment in self.od.chairs[2]], [self.od.creates[0]["AptNum"]])

    async def test_ghls_time_is_read_on_the_clinics_clock(self):
        clinic = await self.fresh_clinic()
        clinic.clinic_timezone = "America/Chicago"
        await self.db.commit()
        await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        self.in_ghl("ghl-new", start="17:00", end="17:30")  # 11:00 in Chicago
        await self.switched_off_and_on()
        await self.run_line()
        [created] = self.od.creates
        self.assertTrue(str(created["AptDateTime"]).startswith("2026-12-01 11:00"), created["AptDateTime"])

    async def test_an_appointment_now_under_another_contact_is_stopped_for_a_person(self):
        event = await self.event("Ann", "Cole", "09:00", appointment="ghl-new")  # saved for contact-Cole
        self.in_ghl("ghl-new", contact="contact-someone-else")
        await self.switched_off_and_on()
        await self.run_line()
        self.assertEqual(self.od.creates, [])
        self.assertEqual((await self.reload(event)).processing_status, "needs_attention")
        [alert] = [alert for alert in await self.alerts() if alert.code == "patient_changed"]
        self.assertIn("save it again", alert.message)

    async def test_a_crm_that_does_not_say_whose_it_is_is_not_taken_for_another_contact(self):
        await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        self.in_ghl("ghl-new")
        del self.ghl.appointments["ghl-new"]["contactId"]
        await self.switched_off_and_on()
        await self.run_line()
        self.assertEqual(len(self.od.creates), 1)

    async def test_an_appointment_ghl_marks_deleted_is_not_booked(self):
        await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        self.in_ghl("ghl-new", deleted=True)
        await self.switched_off_and_on()
        await self.run_line()
        self.assertEqual(self.od.creates, [])

    async def test_an_appointment_deleted_in_ghl_meanwhile_is_not_booked(self):
        event = await self.event("Ann", "Cole", "09:00", appointment="ghl-gone")
        await self.switched_off_and_on()
        await self.run_line()
        self.assertEqual(self.od.creates, [])
        log = await self.sync_log(event)
        self.assertEqual(((await self.reload(event)).processing_status, log.is_billable), ("superseded", False))
        self.assertIn("deleted in GoHighLevel while the clinic was switched off", log.reason)

    async def test_ghl_not_answering_keeps_it_waiting(self):
        event = await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        self.in_ghl("ghl-new")
        await self.switched_off_and_on()
        self.ghl.down = True
        await self.run_line()
        self.assertEqual(((await self.reload(event)).processing_status, self.od.creates), ("waiting", []))

    async def test_a_refused_ghl_key_needs_the_clinic(self):
        event = await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        await self.switched_off_and_on()
        self.ghl.keys_rejected = True
        await self.run_line()
        self.assertEqual(((await self.reload(event)).processing_status, self.od.creates), ("needs_attention", []))
        [alert] = [alert for alert in await self.alerts() if alert.code == "crm_credentials"]
        self.assertIn("cannot be checked before they go to OpenDental", alert.message)

    async def test_a_switch_off_before_it_arrived_does_not_count(self):
        await self.switched_off_and_on(at=now() - timedelta(days=3))
        await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        reads = self.count_reads()
        await self.run_line()
        self.assertEqual(reads, [])
        [created] = self.od.creates
        self.assertTrue(str(created["AptDateTime"]).startswith("2026-12-01 09:00"))

    async def test_a_change_that_only_waited_goes_by_its_saved_copy(self):
        # Nothing was turned away: a later change in GoHighLevel is in the line behind it.
        await self.event("Ann", "Cole", "09:00", appointment="ghl-new")  # saved 30 minutes ago
        reads = self.count_reads()
        await self.run_line()
        self.assertEqual(reads, [])
        self.assertEqual(len(self.od.creates), 1)


class BreakReasonTests(PracticeToCrmTestCase):
    """Codex review, 2026-12-09: staff may chart the missed-appointment code (D9986) after breaking
    the appointment. Its next change, within BREAK_REASON_FOR, asks OpenDental again, and the CRM's
    "cancelled" becomes "noshow". The CRM's own break reasons are kept, never asked over."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        clinic = await self.fresh_clinic()  # GoHighLevel's cancellations go to OpenDental from this calendar
        clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "calendar", "operatories": [1, 2]}],
                                         "Broken": [{"calendar_id": "calendar", "operatories": [1]}]}
        await self.db.commit()
        self.touches = 0

    def touched(self, **changes):
        """The appointment's next change in OpenDental (a note, a call logged): a new delivery, not
        a copy of the last one, which the door drops."""
        self.touches += 1
        return od_row(status="Broken", **{"Note": f"touch {self.touches}", **changes})

    def no_show_charted(self):
        self.od.procedures = [{"ProcNum": 1, "PatNum": 101, "AptNum": 700, "procCode": "D9986",
                               "ProcDate": date.today().isoformat()}]

    async def broken_without_a_code(self):
        await self.booked()
        await self.deliver(od_row(status="Broken"))
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "cancelled")
        self.assertIsNone((await self.appointment()).broken_kind)  # OpenDental has not said why yet
        self.ghl.updates.clear()

    async def crm_says(self, status):
        """GoHighLevel's change to Mr. Cole's appointment, as its webhook saves it."""
        row = await self.appointment()
        payload = {"event_id": row.event_id, "contact_id": "contact-1", "first_name": "Ann", "last_name": "Cole",
                   "BirthDate": "1990-01-01", "Gender": "Female", "Date": "2026-12-01", "start_time": "09:00",
                   "end_time": "09:30", "status": status, "calendar_id": "calendar", "commslog": "",
                   "pop_up": "", "Note": "", "Notes": None, "WirelessPhone": "+15550100123", "Email": None}
        self.db.add(InboundEvent(clinic_id=self.clinic.id, crm_type="ghl", event_id=row.event_id,
                                 contact_id=encrypt_secret("contact-1"), payload=encrypt_json_secret(payload),
                                 processing_status="queued", received_at=now() + timedelta(seconds=1)))
        await self.db.commit()
        await self.run_line()

    async def test_a_no_show_charted_later_reaches_ghl_with_the_next_change(self):
        await self.broken_without_a_code()
        self.no_show_charted()
        result = await self.deliver(self.touched())  # staff touch it again
        self.assertEqual(result["queued"], 1)
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "noshow")
        self.assertEqual((await self.appointment()).broken_kind, NO_SHOW)
        self.assertEqual((await self.deliver(self.touched()))["queued"], 0)  # known now: not asked again

    async def test_still_no_reason_changes_nothing_and_is_not_billed(self):
        await self.broken_without_a_code()
        await self.deliver(self.touched())
        await self.run_line()
        self.assertEqual(self.ghl.updates, [])
        event = (await self.practice_events())[-1]
        log = await self.sync_log(event)
        self.assertEqual((event.processing_status, log.operation, log.is_billable), ("processed", "skipped", False))
        self.assertIsNone((await self.appointment()).broken_kind)  # still looked for

    async def test_a_cancelled_code_charted_later_is_kept_and_not_asked_again(self):
        await self.broken_without_a_code()
        self.od.procedures = [{"ProcNum": 1, "PatNum": 101, "AptNum": 700, "procCode": "D9987",
                               "ProcDate": date.today().isoformat()}]
        await self.deliver(self.touched())
        await self.run_line()
        self.assertEqual(self.ghl.updates, [])  # GoHighLevel already shows it cancelled
        log = await self.sync_log((await self.practice_events())[-1])
        self.assertEqual((log.operation, log.is_billable), ("skipped", False))
        self.assertEqual((await self.appointment()).broken_kind, CANCELLED)
        self.assertEqual((await self.deliver(self.touched()))["queued"], 0)

    async def test_a_week_after_the_break_it_is_no_longer_asked(self):
        await self.broken_without_a_code()
        row = await self.appointment()
        row.status_changed_at = now() - crm_appointment_service.BREAK_REASON_FOR - timedelta(hours=1)
        await self.db.commit()
        self.no_show_charted()
        self.assertEqual((await self.deliver(self.touched()))["queued"], 0)

    async def test_within_the_week_it_is_still_asked(self):
        await self.broken_without_a_code()
        row = await self.appointment()
        row.status_changed_at = now() - crm_appointment_service.BREAK_REASON_FOR + timedelta(hours=1)
        await self.db.commit()
        self.assertEqual((await self.deliver(self.touched()))["queued"], 1)

    async def test_a_visit_first_synced_broken_without_a_code_is_asked_again_too(self):
        await self.deliver(self.touched())
        await self.run_line()
        self.no_show_charted()
        await self.deliver(self.touched())
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "noshow")

    async def test_only_a_broken_appointment_is_asked(self):
        await self.booked()  # Scheduled, no reason: nothing to ask
        self.assertEqual((await self.deliver(od_row(Note="touch")))["queued"], 0)

    async def test_ghls_own_cancellation_coming_back_from_opendental_does_not_join(self):
        await self.booked()
        await self.crm_says("cancelled")
        [(_, sent)] = self.od.updates
        self.assertEqual(sent.AptStatus, "Broken")
        self.assertEqual((await self.appointment()).broken_kind, CANCELLED)  # GoHighLevel said why
        self.assertEqual((await self.deliver(self.touched()))["queued"], 0)

    async def test_a_no_show_marked_in_ghl_is_never_turned_into_a_cancellation(self):
        await self.booked()
        await self.crm_says("noshow")
        self.assertEqual((await self.appointment()).broken_kind, NO_SHOW)
        self.assertEqual((await self.deliver(self.touched()))["queued"], 0)  # OpenDental's echo
        await self.deliver(self.touched(start="2026-12-01 11:00:00"))  # then moved, no code charted
        moved = (await self.practice_events())[-1]
        moved.received_at = now() + timedelta(seconds=2)  # after GoHighLevel's change (SQLite keeps whole seconds)
        await self.db.commit()
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "noshow")

    async def test_a_no_show_marked_in_ghl_on_one_already_broken_is_kept(self):
        await self.broken_without_a_code()
        await self.crm_says("noshow")
        self.assertEqual(self.od.updates, [])  # OpenDental already shows it broken
        self.assertEqual((await self.appointment()).broken_kind, NO_SHOW)
        self.assertEqual((await self.deliver(self.touched()))["queued"], 0)

    async def test_ghl_showing_the_cancellation_it_was_shown_leaves_the_reason_open(self):
        await self.broken_without_a_code()
        await self.crm_says("cancelled")  # GoHighLevel's echo of our own update
        self.assertIsNone((await self.appointment()).broken_kind)
        self.no_show_charted()
        await self.deliver(self.touched())
        charted = (await self.practice_events())[-1]
        charted.received_at = now() + timedelta(seconds=2)  # after GoHighLevel's echo (SQLite keeps whole seconds)
        await self.db.commit()
        await self.run_line()
        [(_, body)] = self.ghl.updates
        self.assertEqual(body.appointmentStatus, "noshow")

    async def test_a_new_ghl_booking_marked_no_show_keeps_the_reason(self):
        event = await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        event.payload = encrypt_json_secret({**decode_json_secret(event.payload), "status": "noshow"})
        await self.db.commit()
        await self.run_line()
        [created] = self.od.creates
        self.assertEqual(created["AptStatus"], "Broken")
        row = await self.db.scalar(select(Appointments).filter_by(event_id="ghl-new"))
        self.assertEqual(row.broken_kind, NO_SHOW)

    async def test_rebooked_in_ghl_forgets_the_reason(self):
        for reason in ("noshow", "cancelled"):
            with self.subTest(reason=reason):
                await self.booked()
                await self.crm_says(reason)
                await self.crm_says("confirmed")
                row = await self.appointment()
                self.assertEqual((row.status, row.broken_kind), ("Scheduled", None))

    async def test_a_new_ghl_booking_marked_cancelled_is_not_asked_about(self):
        event = await self.event("Ann", "Cole", "09:00", appointment="ghl-new")
        event.payload = encrypt_json_secret({**decode_json_secret(event.payload), "status": "cancelled"})
        await self.db.commit()
        await self.run_line()
        row = await self.db.scalar(select(Appointments).filter_by(event_id="ghl-new"))
        self.assertEqual((row.status, row.broken_kind), ("Broken", CANCELLED))  # GoHighLevel said why


class PracticeWebhookRouteTests(PracticeToCrmTestCase):
    async def post(self, rows, *, key="key", emr="opendental", clinic_id=None, path_end=""):
        import httpx
        from main import app
        from app.infrastructure.database import get_db

        async def session():
            yield self.db

        app.dependency_overrides[get_db] = session
        self.addCleanup(app.dependency_overrides.clear)
        request = httpx.Request("POST", f"http://test/webhook/practice/{emr}/{clinic_id or self.clinic.id}{path_end}", json=rows,
                                headers={"Authorization": key, "Event-Type": "WatchTable: Appointment"})
        # Straight to the app in this process: the test guard blocks every client that could go out.
        with patch("app.infrastructure.middleware.async_redis", type("R", (), {"eval": AsyncMock(return_value=1)})()), \
                patch.object(line_queue, "queue_clinic", AsyncMock()):
            response = await httpx.ASGITransport(app=app).handle_async_request(request)
            await response.aread()
            return response

    async def test_the_clinics_opendental_is_heard(self):
        response = await self.post([od_row(), od_row(apt_num=2, chair=7)])
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()["received"], response.json()["queued"]), (2, 1))

    async def test_a_word_added_to_the_address_reaches_the_same_webhook(self):
        # OpenDental's own example posts to the subscription's URL with a word added.
        response = await self.post([od_row()], path_end="/appointmentevent")
        self.assertEqual((response.status_code, response.json()["queued"]), (200, 1))

    async def test_nothing_is_taken_before_the_first_load_has_finished(self):
        # Owner, 2026-12-08: the first load copies the appointments as they are; only changes
        # from that moment on count. Answered 200, so OpenDental does not keep sending them.
        self.clinic.connection("practice").first_load_done_at = None
        await self.db.commit()
        response = await self.post([od_row()])
        self.assertEqual((response.status_code, response.json()["received"], response.json()["queued"]), (200, 1, 0))
        self.assertEqual(await self.practice_events(), [])
        self.assertIsNone(self.clinic.connection("practice").last_change_at)

    async def test_nothing_is_taken_from_a_switched_off_clinic(self):
        # Owner, 2026-12-08: blocked from the moment it is switched off. Answered as taken (200), so
        # OpenDental drops the batch: a refusal would make it try again every few seconds, re-read up
        # to three days of changes on the office's server each time, and deliver them all once the
        # clinic is switched on again.
        clinic = await self.fresh_clinic()
        clinic.is_disabled = True
        await self.db.commit()
        response = await self.post([od_row(), od_row(apt_num=3)])
        self.assertEqual((response.status_code, response.json()["received"], response.json()["queued"]), (200, 2, 0))
        self.assertEqual(await self.practice_events(), [])
        self.assertIsNone((await self.fresh_clinic()).connection("practice").last_change_at)
        self.assertEqual((await self.post([od_row()], key="wrong")).status_code, 403)  # still only its own OpenDental

    async def test_each_delivery_notes_when_it_arrived(self):
        before = now()
        await self.post([od_row(apt_num=2, chair=7)])  # nothing to queue: it still proves OpenDental sends
        arrived = (await self.fresh_clinic()).connection("practice").last_change_at
        self.assertGreaterEqual(arrived.replace(tzinfo=arrived.tzinfo or timezone.utc), before)

    async def test_anyone_else_is_refused_before_the_body_is_read(self):
        self.assertEqual((await self.post([od_row()], key="wrong")).status_code, 403)
        self.assertEqual((await self.post([od_row()], emr="dentrix")).status_code, 403)
        self.assertEqual((await self.post([od_row()], clinic_id=uuid4())).status_code, 404)
        self.assertEqual(await self.practice_events(), [])


if __name__ == "__main__":
    unittest.main()
