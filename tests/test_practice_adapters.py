"""Each dental-system adapter translates the core's actions into its vendor's API correctly.

The fakes stand in for the vendor's HTTP client and record exactly what the adapter sent.
A new dental system's adapter gets a test class like OpenDentalAdapterTests.
"""
from datetime import date, datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from runtime_support import configure_test_environment
configure_test_environment()

from app.domain.errors import IncompleteAnswer, UnexpectedAnswer
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice import registry
from app.integrations.practice.ports import NewAppointment, PracticeSystem
from app.integrations.practice.registry import practice_system_for, practice_system_name
from app.schemas.api import patient_model
from app.integrations.practice.opendental.payloads import patient_payload
from app.services.clinic_connections import CREDENTIAL_NAMES, encrypted
from clinic_rows import connections, lookup


class FakeOpenDentalClient:
    def __init__(self):
        self.search_patients = AsyncMock(return_value=[])
        self.create_patient = AsyncMock(return_value={"PatNum": 101})
        self.get_appointments_in_operatory = AsyncMock(return_value=[])
        self.get_patient_appointments = AsyncMock(return_value=[])
        self.create_appointments = AsyncMock(return_value={"AptNum": 500})
        self.update_appointment = AsyncMock(return_value={})
        self.update_appointment_note = AsyncMock(return_value={})
        self.create_commslog = AsyncMock(return_value={})
        self.create_pops = AsyncMock(return_value={})


def appointments(first, count, *, at="2026-12-01 10:00:00"):
    """count appointments numbered from first: a page of OpenDental's answer."""
    return [{"AptNum": n, "PatNum": 12, "AptDateTime": at, "Pattern": "X"} for n in range(first, first + count)]


def patients(first, count):
    """count patients named Cole, born 1990-01-01, numbered from first: a page of a patient search."""
    return [{"PatNum": n, "FName": "Ann", "LName": "Cole", "Birthdate": "1990-01-01"} for n in range(first, first + count)]


class OpenDentalAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = FakeOpenDentalClient()
        self.practice = OpenDentalPractice(self.client)

    async def test_a_patients_appointments_are_read_page_by_page(self):
        page = [{"AptNum": n, "PatNum": 12, "AptDateTime": "2026-12-01 09:00:00", "Pattern": "XXXXXX",
                 "SecDateTEntry": "2026-11-20 10:15:00"} for n in range(1, 101)]
        last = [{"AptNum": 101, "PatNum": 12, "AptDateTime": "2026-12-02 09:00:00", "Pattern": "XX",
                 "SecDateTEntry": "0001-01-01 00:00:00"},
                {"AptNum": 900, "PatNum": 99, "AptDateTime": "2026-12-02 10:00:00", "Pattern": "XX"}]  # an old system ignoring PatNum
        self.client.get_patient_appointments.side_effect = [page, last]
        bookings = await self.practice.patient_bookings(12)
        # Fewer than 100 rows: that was the last page (OpenDental's own rule), so no third call.
        self.assertEqual([call.kwargs["offset"] for call in self.client.get_patient_appointments.await_args_list],
                         [0, 100])
        self.assertEqual(len(bookings), 101)  # patient 99's appointment is left out
        self.assertEqual(bookings[0].entered_at, datetime(2026, 11, 20, 10, 15))
        self.assertIsNone(bookings[-1].entered_at)  # OpenDental's "never set"

    async def test_a_list_that_never_ends_is_called_incomplete(self):
        self.client.get_patient_appointments.side_effect = lambda patient, offset: appointments(offset + 1, 100)
        self.assertIsNone(await self.practice.patient_bookings(12))

    async def test_a_list_whose_next_page_is_the_first_again_is_called_incomplete(self):
        self.client.get_patient_appointments.side_effect = lambda patient, offset: appointments(1, 100)  # Offset ignored
        self.assertIsNone(await self.practice.patient_bookings(12))

    async def test_a_chairs_day_is_read_to_its_last_page(self):
        clash = appointments(101, 1, at="2026-12-01 09:00:00")
        self.client.get_appointments_in_operatory.side_effect = [appointments(1, 100), clash]
        bookings = await self.practice.chair_bookings(2, date(2026, 12, 1))
        self.assertEqual([call.kwargs["offset"] for call in self.client.get_appointments_in_operatory.await_args_list],
                         [0, 100])
        self.assertEqual((len(bookings), bookings[-1].start), (101, datetime(2026, 12, 1, 9)))

    async def test_a_row_on_two_pages_counts_once(self):
        # A booking was added while the day was read: the first page's last row moved to the second.
        self.client.get_appointments_in_operatory.side_effect = [appointments(1, 100), appointments(100, 2)]
        bookings = await self.practice.chair_bookings(2, date(2026, 12, 1))
        self.assertEqual([booking.appointment_id for booking in bookings], list(range(1, 102)))

    async def test_a_chairs_day_that_cannot_be_read_in_full_is_refused(self):
        for answer in (lambda *day, offset: appointments(1, 100),             # Offset ignored
                       lambda *day, offset: appointments(offset + 1, 100)):  # more pages than are read
            self.client.get_appointments_in_operatory.reset_mock()
            self.client.get_appointments_in_operatory.side_effect = answer
            with self.assertRaises(IncompleteAnswer) as refused:
                await self.practice.chair_bookings(2, date(2026, 12, 1))
            self.assertIn("chair 2 on 2026-12-01", str(refused.exception))
            self.assertEqual(self.client.get_appointments_in_operatory.await_count, 10)  # then it stops asking

    async def test_an_empty_list_means_nothing_was_found(self):
        self.assertEqual(await self.practice.chair_bookings(2, date(2026, 12, 1)), [])
        self.assertEqual(await self.practice.patient_bookings(12), [])
        self.assertEqual(await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01"), [])

    async def test_an_answer_that_is_not_a_list_of_records_is_refused(self):
        for answer in (None, {}, {"error": "busy"}, "maintenance", [7], [None]):
            with self.subTest(answer=answer):
                self.client.get_appointments_in_operatory.side_effect = None
                self.client.get_appointments_in_operatory.return_value = answer
                self.client.get_patient_appointments.side_effect = None
                self.client.get_patient_appointments.return_value = answer
                self.client.search_patients.return_value = answer
                for read in (lambda: self.practice.chair_bookings(2, date(2026, 12, 1)),
                             lambda: self.practice.patient_bookings(12),
                             lambda: self.practice.find_patients(last_name="Cole", birth_date="1990-01-01")):
                    with self.assertRaises(UnexpectedAnswer):
                        await read()

    async def test_an_appointment_without_what_the_core_reads_is_refused(self):
        good = {"AptNum": 7, "PatNum": 12, "AptDateTime": "2026-12-01 09:00:00", "Pattern": "XXXXXX"}
        for broken in ({"Pattern": None}, {"Pattern": ""}, {"AptNum": None}, {"AptNum": "seven"}, {"AptNum": 0},
                       {"AptDateTime": None}, {"AptDateTime": "tomorrow"}, {"PatNum": "twelve"}):
            with self.subTest(broken=broken):
                self.client.get_appointments_in_operatory.return_value = [good | broken]
                with self.assertRaises(UnexpectedAnswer):  # no length: it would overlap nothing, so look free
                    await self.practice.chair_bookings(2, date(2026, 12, 1))

    async def test_a_patient_without_a_patnum_is_refused(self):
        for patnum in (None, 0, "twelve"):
            with self.subTest(patnum=patnum):
                self.client.search_patients.return_value = [{"PatNum": patnum, "FName": "Ann", "LName": "Cole",
                                                             "Birthdate": "1990-01-01"}]
                with self.assertRaises(UnexpectedAnswer):  # else Ann would be linked to patient number 0
                    await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01")

    async def test_ids_are_taken_exactly_as_sent_or_refused(self):
        # int() would make 7.9 patient 7 and "1_000" appointment 1000: someone else's record.
        patient = patient_model(FName="Ann", LName="Cole", Birthdate="1990-01-01")
        appointment = NewAppointment(patient_id=12, chair=2, start=datetime(2026, 12, 1, 9),
                                     end=datetime(2026, 12, 1, 9, 30), status="Scheduled", note="")
        day = date(2026, 12, 1)
        for bad in (7.9, 7.0, "7.9", "1_000", "+12", "-3", "seven", "", None, True, 0, -3):
            with self.subTest(bad=bad):
                self.client.search_patients.return_value = [{"PatNum": bad, "FName": "Ann", "LName": "Cole"}]
                self.client.get_appointments_in_operatory.return_value = [
                    {"AptNum": bad, "PatNum": 12, "AptDateTime": "2026-12-01 09:00:00", "Pattern": "X"}]
                self.client.create_patient.return_value = {"PatNum": bad}
                self.client.create_appointments.return_value = {"AptNum": bad}
                for read in (lambda: self.practice.find_patients(last_name="Cole", birth_date="1990-01-01"),
                             lambda: self.practice.chair_bookings(2, day),
                             lambda: self.practice.create_patient(patient),
                             lambda: self.practice.create_appointment(appointment)):
                    with self.assertRaises(UnexpectedAnswer):
                        await read()
        for bad in (7.9, "1_000", True, "seven"):  # the patient on an appointment
            with self.subTest(patient=bad):
                self.client.get_appointments_in_operatory.return_value = [
                    {"AptNum": 7, "PatNum": bad, "AptDateTime": "2026-12-01 09:00:00", "Pattern": "X"}]
                with self.assertRaises(UnexpectedAnswer):
                    await self.practice.chair_bookings(2, day)

        self.client.search_patients.return_value = [{"PatNum": " 12 ", "FName": "Ann", "LName": "Cole"}]
        self.assertEqual((await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01"))[0].patient_id, 12)
        self.client.get_appointments_in_operatory.return_value = [
            {"AptNum": "7", "PatNum": None, "AptDateTime": "2026-12-01 09:00:00", "Pattern": "X"}]
        [booking] = await self.practice.chair_bookings(2, day)
        self.assertEqual((booking.appointment_id, booking.patient_id), (7, None))  # no patient: none

    async def test_the_chair_read_asks_for_the_chair_the_day_and_the_page(self):
        from app.integrations.practice.opendental.client import openDentalApi
        client = object.__new__(openDentalApi)
        client._request = AsyncMock(return_value=[])
        await client.get_appointments_in_operatory("2", "2026-12-01", "2026-12-01")
        await client.get_appointments_in_operatory("2", "2026-12-01", "2026-12-01", offset=100)
        day = {"Op": "2", "dateStart": "2026-12-01", "dateEnd": "2026-12-01"}
        self.assertEqual([call.kwargs["params"] for call in client._request.await_args_list],
                         [day, {**day, "Offset": 100}])  # the first page is a plain GET, as OpenDental advises

    async def test_the_patient_read_asks_for_the_patient_and_the_page(self):
        from app.integrations.practice.opendental.client import openDentalApi
        client = object.__new__(openDentalApi)  # no clinic needed: only the request it sends is checked
        client._request = AsyncMock(return_value=[])
        await client.get_patient_appointments(12, offset=100)
        client._request.assert_awaited_once_with("GET", "/appointments", params={"PatNum": 12, "Offset": 100})

    def test_it_is_a_practice_system(self):
        self.assertIsInstance(self.practice, PracticeSystem)
        self.assertEqual(self.practice.name, "OpenDental")

    async def test_patients_come_back_in_the_cores_words(self):
        self.client.search_patients.return_value = [
            {"PatNum": 12, "FName": "Ann", "LName": "Cole", "Birthdate": "1990-01-01T00:00:00"}]
        [patient] = await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01")
        self.assertEqual((patient.patient_id, patient.first_name, patient.last_name, patient.birth_date),
                         (12, "Ann", "Cole", "1990-01-01"))
        self.client.search_patients.assert_awaited_once_with(last_name="Cole", date_of_birth="1990-01-01", offset=0)

    async def test_a_patient_search_is_read_to_its_last_page(self):
        # A match on the second page counts as much as one on the first: missing it could link
        # an appointment to the wrong one of two identical patients.
        self.client.search_patients.side_effect = [patients(1, 100), patients(101, 1)]
        found = await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01")
        self.assertEqual([call.kwargs["offset"] for call in self.client.search_patients.await_args_list], [0, 100])
        self.assertEqual([patient.patient_id for patient in found], list(range(1, 102)))

    async def test_a_patient_search_that_cannot_be_read_in_full_is_refused(self):
        for answer in (lambda *, last_name, date_of_birth, offset: patients(1, 100),           # Offset ignored
                       lambda *, last_name, date_of_birth, offset: patients(offset + 1, 100)):  # never ends
            with self.subTest(answer=answer):
                self.client.search_patients = AsyncMock(side_effect=answer)
                with self.assertRaises(IncompleteAnswer):
                    await self.practice.find_patients(last_name="Cole", birth_date="1990-01-01")
                self.assertEqual(self.client.search_patients.await_count, 10)  # then it stops asking

    async def test_the_patient_search_asks_for_the_name_birth_date_and_page(self):
        from app.integrations.practice.opendental.client import openDentalApi
        client = object.__new__(openDentalApi)  # no clinic needed: only the request it sends is checked
        client._request = AsyncMock(return_value=[])
        await client.search_patients("Cole", "1990-01-01")
        await client.search_patients("Cole", "1990-01-01", offset=100)
        search = {"Lname": "Cole", "BirthDate": "1990-01-01"}
        self.assertEqual([call.kwargs["params"] for call in client._request.await_args_list],
                         [search, {**search, "Offset": 100}])  # the first page is a plain GET

    async def test_a_new_patient_returns_its_patnum(self):
        patient = patient_model(FName="Ann", LName="Cole", Birthdate="1990-01-01")
        self.assertEqual(await self.practice.create_patient(patient), 101)
        self.client.create_patient.return_value = {}
        with self.assertRaises(UnexpectedAnswer):  # no PatNum: the journal must treat the outcome as unknown
            await self.practice.create_patient(patient)

    async def test_a_chairs_day_becomes_bookings_with_their_length_from_the_pattern(self):
        self.client.get_appointments_in_operatory.return_value = [
            {"AptNum": 7, "PatNum": 12, "AptDateTime": "2026-12-01 09:00:00", "Pattern": "XXXXXX"}]
        [booking] = await self.practice.chair_bookings(2, date(2026, 12, 1))
        self.assertEqual((booking.appointment_id, booking.patient_id, booking.start, booking.end),
                         (7, 12, datetime(2026, 12, 1, 9), datetime(2026, 12, 1, 9, 30)))
        self.client.get_appointments_in_operatory.assert_awaited_once_with("2", "2026-12-01", "2026-12-01", offset=0)

    async def test_a_new_appointment_is_written_the_way_opendental_wants_it(self):
        apt_num = await self.practice.create_appointment(NewAppointment(
            patient_id=12, chair=2, start=datetime(2026, 12, 1, 9), end=datetime(2026, 12, 1, 9, 30),
            status="Scheduled", note="Bring x-rays"))
        self.assertEqual(apt_num, 500)
        sent = self.client.create_appointments.await_args.kwargs["appointment_data"]
        self.assertEqual((sent.PatNum, sent.Op, sent.AptDateTime, sent.Pattern, sent.AptStatus, sent.Note),
                         (12, "2", "2026-12-01 09:00:00", "XXXXXX", "Scheduled", "Bring x-rays"))

    async def test_a_move_without_a_note_leaves_opendentals_note_alone(self):
        await self.practice.move_appointment(500, chair=1, start=datetime(2026, 12, 1, 11),
                                             end=datetime(2026, 12, 1, 11, 45), status="Scheduled")
        call = self.client.update_appointment.await_args.kwargs
        self.assertEqual(call["Aptnum"], 500)
        self.assertEqual((call["appointment_data"].Pattern, call["appointment_data"].Note), ("X" * 9, None))

    async def test_notes_comm_logs_and_popups(self):
        await self.practice.replace_note(500, "Running late")
        self.client.update_appointment_note.assert_awaited_once_with(Aptnum=500, note="Running late")
        await self.practice.add_comm_log(12, "Called the patient")
        sent = self.client.create_commslog.await_args.kwargs["comms_logs"]
        self.assertEqual((sent.PatNum, sent.commlogs), (12, "Called the patient"))
        await self.practice.add_popup(12, "Allergic to latex")
        sent = self.client.create_pops.await_args.kwargs["pops"]
        self.assertEqual((sent.PatNum, sent.pop_ups), (12, "Allergic to latex"))


class FakeDentalSystem:
    """Another dental system's adapter, as one built later would be listed in the registry."""
    name = "Dentrix"

    def __init__(self, clinic, keys):
        self.clinic, self.keys = clinic, keys

    @classmethod
    def for_clinic(cls, clinic, keys):
        return cls(clinic, keys)


class PracticeRegistryTests(unittest.TestCase):
    """Each clinic uses the dental system it chose at registration (the owner's decision of
    2026-12-06): the registry reads it from the clinic's practice connection, never a fixed one."""

    def clinic(self, emr_type):
        return SimpleNamespace(id=1, clinic_number=7, is_disabled=False, connection=lookup(connections(emr_type=emr_type)))

    def test_each_clinic_gets_the_adapter_and_name_of_the_system_it_chose(self):
        # Another system has its own key names: its keys are read by those names, not OpenDental's.
        with patch.dict(registry._SYSTEMS, {"dentrix": FakeDentalSystem}), \
             patch.dict(CREDENTIAL_NAMES, {"dentrix": ("api_token",)}):
            dentrix, opendental = self.clinic("dentrix"), self.clinic("opendental")
            dentrix.connection("practice").credentials = encrypted({"api_token": "token"})
            system = practice_system_for(dentrix)
            self.assertIsInstance(system, FakeDentalSystem)
            self.assertEqual((system.clinic, system.keys), (dentrix, {"api_token": "token"}))
            self.assertEqual(practice_system_for(dentrix, keys={"api_token": "new"}).keys, {"api_token": "new"})
            self.assertEqual(practice_system_name(dentrix), "Dentrix")
            self.assertIsInstance(practice_system_for(opendental), OpenDentalPractice)
            self.assertEqual(practice_system_name(opendental), "OpenDental")

    def test_a_system_without_an_adapter_keeps_its_name_and_cannot_be_synced(self):
        curve = self.clinic("curvehero")  # dropped until customers ask (owner, 2026-12-16)
        self.assertEqual(practice_system_name(curve), "curvehero")
        with self.assertRaises(LookupError):
            practice_system_for(curve)

    def test_a_clinic_registered_before_it_could_choose_is_opendental(self):
        # Registered by the code before clinic_integrations, which connected to OpenDental only.
        old = SimpleNamespace(id=1, clinic_number=7, connection=lambda kind: None)
        self.assertEqual(practice_system_name(old), "OpenDental")


class AnswerTrackerTests(unittest.IsolatedAsyncioTestCase):
    """The worker records clinic health from whether the dental system answered during an event."""

    def setUp(self):
        from app.services.clinic_health import AnswerTracker
        self.client = FakeOpenDentalClient()
        self.tracked = AnswerTracker(OpenDentalPractice(self.client))

    async def test_a_result_is_an_answer(self):
        self.assertFalse(self.tracked.answered)
        await self.tracked.find_patients(last_name="Cole", birth_date="1990-01-01")
        self.assertTrue(self.tracked.answered)
        self.assertEqual(self.tracked.name, "OpenDental")  # everything else passes straight through

    async def test_a_refusal_is_an_answer_too(self):
        from app.integrations.practice.opendental.client import OpenDentalRequestError
        self.client.search_patients.side_effect = OpenDentalRequestError("no")
        with self.assertRaises(OpenDentalRequestError):
            await self.tracked.find_patients(last_name="Cole", birth_date="1990-01-01")
        self.assertTrue(self.tracked.answered)

    async def test_silence_or_rejected_keys_are_not(self):
        from app.integrations.practice.opendental.client import OpenDentalAuthError, OpenDentalUnavailableError
        for failure in (OpenDentalUnavailableError("down"), OpenDentalAuthError("bad keys")):
            self.client.search_patients.side_effect = failure
            with self.subTest(failure=type(failure).__name__), self.assertRaises(type(failure)):
                await self.tracked.find_patients(last_name="Cole", birth_date="1990-01-01")
            self.assertFalse(self.tracked.answered)


class OpenDentalPatientBodyTests(unittest.TestCase):
    """What OpenDental is sent for a new patient (Patients POST: only LName and FName are required)."""

    def test_details_a_patient_does_not_have_are_left_out_not_sent_empty(self):
        # Owner, 2026-12-07: email is optional. Left out, OpenDental keeps its own default; sent as
        # null, an empty field could be refused and the patient never added.
        body = patient_payload(patient_model(FName="Ann", LName="Cole", Birthdate="1990-01-01", WirelessPhone="555"))
        self.assertEqual(body, {"LName": "Cole", "FName": "Ann", "Birthdate": "1990-01-01", "WirelessPhone": "555"})

    def test_a_blank_detail_is_left_out_too(self):
        # GoHighLevel sends an empty contact field as "". OpenDental takes only "Male", "Female" or
        # "Unknown" for gender, so a blank one is left out and OpenDental records "Unknown".
        body = patient_payload(patient_model(FName="Ann", LName="Cole", Birthdate="1990-01-01", Gender="",
                                             WirelessPhone="  ", Address=""))
        self.assertEqual(body, {"LName": "Cole", "FName": "Ann", "Birthdate": "1990-01-01"})

    def test_every_detail_given_is_sent(self):
        body = patient_payload(patient_model(FName="Ann", LName="Cole", Gender="Female", Address="12 Main St",
                                             Birthdate="1990-01-01", WirelessPhone="555", Email="ann@example.com"))
        self.assertEqual(body, {"LName": "Cole", "FName": "Ann", "Gender": "Female", "Birthdate": "1990-01-01",
                                "Address": "12 Main St", "WirelessPhone": "555", "Email": "ann@example.com"})


if __name__ == "__main__":
    unittest.main()
