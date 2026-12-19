"""A clinic's NPI (app.domain.npi), and the national registry FumiSync reads it from
(app.integrations.npi).

- A number is checked by its own check digit before anything is asked.
- The registry's record is read into the core's terms: a practice by its legal name, a dentist
  by their own; one it cannot read is never taken as "no such NPI".
- Each way the registry can fail to answer becomes the right kind of failure.

The answers come from httpx.MockTransport, shaped as the registry's real ones (read 2026-12-17);
the names in them are made up. No request leaves this machine.
"""
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from runtime_support import configure_test_environment
configure_test_environment()

from app.config import settings
from app.domain.errors import ProviderUnavailable, RequestRefused, UnexpectedAnswer
from app.domain.npi import INDIVIDUAL, ORGANISATION, Registered, is_npi
from app.domain.operations import RequestNotSent
from app.infrastructure import http_client
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.integrations.npi import registry
from app.integrations.npi.nppes import client
from app.integrations.npi.nppes.adapter import NppesRegistry, read_answer
from app.integrations.npi.ports import NpiRegistry

NPI = "1234567893"      # the standard example of a number whose check digit is right
DENTIST = "1245319599"  # another one


def practice(**changes) -> dict:
    record = {
        "number": NPI, "enumeration_type": "NPI-2",
        "basic": {"organization_name": "DOWNTOWN DENTAL PLLC", "organizational_subpart": "NO", "status": "A",
                  "authorized_official_first_name": "ADA", "authorized_official_last_name": "OKONKWO"},
        "addresses": [
            {"address_1": "PO BOX 12", "address_purpose": "MAILING", "city": "ALBANY", "state": "NY",
             "postal_code": "122010012"},
            {"address_1": "1 MAIN ST", "address_purpose": "LOCATION", "city": "OCEANSIDE", "state": "NY",
             "postal_code": "115722114", "telephone_number": "646-555-0100"}],
        "taxonomies": [
            {"code": "261QD0000X", "desc": "Clinic/Center, Dental", "primary": False, "state": None, "license": None},
            {"code": "1223G0001X", "desc": "Dentist, General Practice", "primary": True, "state": None, "license": None}],
        "other_names": [{"code": "3", "organization_name": "SMILES", "type": "Doing Business As"}],
        "identifiers": [], "endpoints": [], "practiceLocations": [],
    }
    record.update(changes)
    return record


def dentist(**basic) -> dict:
    return practice(number=DENTIST, enumeration_type="NPI-1", basic={
        "first_name": "RICHARD", "last_name": "ROE", "middle_name": "ALLEN", "credential": "dds", "name_prefix": "Dr.",
        "name_suffix": "--", "sole_proprietor": "YES", "status": "A", **basic})


def found(*records) -> dict:
    return {"result_count": len(records), "results": list(records)}


class TheNumberItselfTests(unittest.TestCase):
    def test_ten_digits_with_the_right_check_digit_are_an_npi(self):
        for number in (NPI, DENTIST, " 1234567893 "):
            with self.subTest(number=number):
                self.assertTrue(is_npi(number))

    def test_anything_else_is_not(self):
        # The too short and too long ones have a last digit that checks the others: the length alone refuses them.
        cases = {"one digit off": "1234567890", "two digits swapped": "1234567983", "too short": "123456784",
                 "too long": "12345678905", "one digit": "2", "a letter": "12345A7893", "empty": "", "spaces inside": "12345 67893",
                 "other digits": "١٢٣٤٥٦٧٨٩٣", "a dash": "123-456-7893"}
        for name, number in cases.items():
            with self.subTest(name):
                self.assertFalse(is_npi(number))

    def test_every_other_last_digit_is_refused(self):
        self.assertEqual([digit for digit in "0123456789" if is_npi(NPI[:9] + digit)], ["3"])


class ReadingTheRegistrysAnswerTests(unittest.TestCase):
    def test_a_practice_is_read_by_its_legal_name(self):
        self.assertEqual(read_answer(found(practice()), NPI), Registered(
            npi=NPI, name="DOWNTOWN DENTAL PLLC", kind=ORGANISATION, active=True,
            speciality="Dentist, General Practice", address="1 MAIN ST, OCEANSIDE, NY"))

    def test_a_dentist_is_read_by_their_own_name(self):
        record = read_answer(found(dentist()), DENTIST)
        self.assertEqual((record.name, record.kind, record.active), ("RICHARD ROE, dds", INDIVIDUAL, True))
        self.assertEqual(read_answer(found(dentist(credential="--")), DENTIST).name, "RICHARD ROE")
        self.assertEqual(read_answer(found(dentist(credential=None)), DENTIST).name, "RICHARD ROE")

    def test_no_record_is_no_such_npi(self):
        self.assertIsNone(read_answer(found(), NPI))

    def test_a_record_not_marked_active_is_not_active(self):
        for status in ("D", "", None, "a "):
            with self.subTest(status=status):
                record = practice()
                record["basic"]["status"] = status
                self.assertEqual(read_answer(found(record), NPI).active, status == "a ")

    def test_the_place_it_practises_is_shown_and_the_first_speciality_when_none_is_marked(self):
        record = practice(addresses=[{"address_1": "PO BOX 12", "address_purpose": "MAILING", "city": "ALBANY",
                                      "state": "NY"}],
                          taxonomies=[{"desc": "Clinic/Center, Dental", "primary": False},
                                      {"desc": "Dentist, General Practice", "primary": False}])
        read = read_answer(found(record), NPI)
        self.assertEqual((read.address, read.speciality), ("PO BOX 12, ALBANY, NY", "Clinic/Center, Dental"))
        suite = practice(addresses=[{"address_1": "1 MAIN ST", "address_2": "SUITE 4", "address_purpose": "LOCATION",
                                     "city": "OCEANSIDE", "state": "NY"}])
        self.assertEqual(read_answer(found(suite), NPI).address, "1 MAIN ST SUITE 4, OCEANSIDE, NY")

    def test_a_record_with_no_address_or_speciality_is_still_read(self):
        for missing in ({"addresses": [], "taxonomies": []}, {"addresses": None, "taxonomies": None},
                        {"addresses": ["?"], "taxonomies": ["?"]}):
            with self.subTest(missing=missing):
                read = read_answer(found(practice(**missing)), NPI)
                self.assertEqual((read.name, read.address, read.speciality), ("DOWNTOWN DENTAL PLLC", "", ""))

    def test_an_answer_that_cannot_be_read_is_never_no_such_npi(self):
        nameless = practice()
        nameless["basic"]["organization_name"] = "  "
        cases = {"not an object": ["x"], "no results": {"result_count": 1}, "results not a list": {"results": {}},
                 "a record that is no object": found("x"), "no basic": found(practice(basic=None)),
                 "another number": found(practice(number="1245319599")), "no number": found(practice(number=None)),
                 "an unknown kind": found(practice(enumeration_type="NPI-3")), "no name": found(nameless),
                 "a dentist with no name": found(dentist(first_name="--", last_name=""))}
        for name, answer in cases.items():
            with self.subTest(name):
                with self.assertRaises(UnexpectedAnswer):
                    read_answer(answer, NPI if name != "a dentist with no name" else DENTIST)


class Served(unittest.IsolatedAsyncioTestCase):
    """The registry answered by `self.reply(request)` instead of a server, with a fresh breaker."""

    def setUp(self):
        self.requests: list[httpx.Request] = []
        self.reply = lambda request: httpx.Response(200, json=found(practice()))

        def serve(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.reply(request)

        new_client = http_client._new_client
        for patcher in (patch.object(http_client, "_new_client",
                                     side_effect=lambda: new_client(transport=httpx.MockTransport(serve))),
                        patch.object(settings, "npi_registry_url", "https://npiregistry.cms.hhs.gov/api/"),
                        patch.object(http_client.asyncio, "sleep", AsyncMock()),
                        patch.object(client, "_BREAKER", CircuitBreaker(max_failures=5, reset_timeout=30,
                                                                        half_open_max_calls=1, name="nppes-test"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await http_client.close_shared_client()

    def replies(self, status_code, body=None):
        self.reply = lambda request: httpx.Response(status_code, json=body)


class AskingTheRegistryTests(Served):
    def test_the_registry_in_use_is_the_national_one(self):
        self.assertIsInstance(registry.npi_registry(), NpiRegistry)
        self.assertEqual(registry.npi_registry().name, "nppes")

    async def test_one_number_is_asked_for_and_nothing_else_is_sent(self):
        record = await NppesRegistry().find(f" {NPI} ", waiting=True)
        self.assertEqual(record.name, "DOWNTOWN DENTAL PLLC")
        request, = self.requests
        self.assertEqual((request.method, request.url.host, request.url.path), ("GET", "npiregistry.cms.hhs.gov", "/api/"))
        self.assertEqual(dict(request.url.params), {"version": "2.1", "number": NPI})
        self.assertNotIn("authorization", request.headers)
        self.assertEqual(request.content, b"")

    async def test_a_number_the_registry_does_not_hold_is_none(self):
        self.replies(200, found())
        self.assertIsNone(await NppesRegistry().find(NPI, waiting=True))

    async def test_a_number_the_registry_refuses_is_a_refusal(self):
        self.replies(200, {"Errors": [{"description": "NPI must be 10 digits", "field": "number", "number": "06"}]})
        with self.assertRaises(RequestRefused):
            await NppesRegistry().find(NPI, waiting=True)
        self.replies(400, {"message": "bad"})
        with self.assertRaises(RequestRefused):
            await NppesRegistry().find(NPI, waiting=True)

    async def test_an_outage_is_unavailable_and_a_waiting_person_is_not_kept(self):
        for status_code in (500, 503, 429):
            with self.subTest(status_code=status_code):
                self.requests.clear()
                self.replies(status_code, {})
                with self.assertRaises(ProviderUnavailable):
                    await NppesRegistry().find(NPI, waiting=True)
                self.assertEqual(len(self.requests), 1)

    async def test_a_background_read_is_tried_again(self):
        self.replies(503, {})
        with self.assertRaises(ProviderUnavailable):
            await NppesRegistry().find(NPI)
        self.assertEqual(len(self.requests), 3)

    async def test_no_connection_means_nothing_was_sent(self):
        def unreachable(request):
            raise httpx.ConnectError("no route", request=request)
        self.reply = unreachable
        with self.assertRaises(ProviderUnavailable) as raised:
            await NppesRegistry().find(NPI, waiting=True)
        self.assertIsInstance(raised.exception, RequestNotSent)

    async def test_a_page_that_is_not_json_is_not_read_as_no_such_npi(self):
        self.reply = lambda request: httpx.Response(200, text="<html>Down for maintenance</html>")
        with self.assertRaises(UnexpectedAnswer):
            await NppesRegistry().find(NPI, waiting=True)


if __name__ == "__main__":
    unittest.main()
