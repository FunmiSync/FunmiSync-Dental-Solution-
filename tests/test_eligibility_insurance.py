"""Insurance on file, and which insurer it is (eligibility, step 2).

- app.domain.insurers: a clinic's carrier is matched to one of the clearinghouse's insurers only
  by its exact electronic id or its exact name; anything else is for a person to choose.
- Stedi's insurer search, read into the core's terms.
- Open Dental's Family Module insurance, read into the core's terms.
- services.eligibility.insurers: each clinic's carrier is looked up once and remembered.
- services.eligibility.insurance: a patient's primary dental plan as a question for the insurer,
  or why none can be asked.

SQLite, a fake dental system and a fake insurer list; Stedi's search answered by
httpx.MockTransport, shaped as it really answered on 2026-12-17. No request leaves this machine.
"""
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import func, select

from app.config import settings
from app.domain import eligibility as rule
from app.domain import insurers as insurer_rule
from app.domain.eligibility import Outcome, Person
from app.domain.errors import IncompleteAnswer, NotFound, ProviderUnavailable, RequestRefused, UnexpectedAnswer
from app.domain.insurers import (
    BY_ID, BY_NAME, CHECKS_NEED_ENROLMENT, CHECKS_NOT_SUPPORTED, CHECKS_SUPPORTED, MATCHED, NOT_FOUND, TO_CHOOSE,
    Carrier, Payer, match,
)
from app.integrations.eligibility import registry as eligibility_registry
from app.integrations.eligibility.ports import PayerDirectory
from app.integrations.eligibility.stedi.adapter import StediEligibility, read_payers
from app.integrations.practice import registry as practice_registry
from app.integrations.practice.nexhealth.adapter import DentrixPractice, insurer_ref
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.ports import (
    OTHER_RELATIONSHIP, CoverageOnFile, InsuranceCarrier, PatientDetails, PracticeCarriers, PracticeInsurance,
)
from app.models.entities import ClinicInsurer, RegisteredClinics, Users
from app.services.eligibility import checking, insurance, insurers, write_back
from clinic_rows import connections
from local_database import close_local_session, local_session
from test_stedi_eligibility import Served

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
VISIT = date(2026, 12, 18)
NPI = "1999999984"

CIGNA = Payer("HGJLR", "62308", "Cigna", frozenset({"62308", "SX071", "10050"}), frozenset({"Cigna Healthcare", "CIGNA"}))
CIGNA_DENTAL = Payer("JWKXK", "62308D", "Cigna Dental", frozenset({"62308D"}))
METLIFE = Payer("KNDAF", "10134", "MetLife Dental Family", frozenset({"10134", "65978", "CX030"}), frozenset({"MetLife"}))
DELTA_CA = Payer("QNJCP", "77777", "Delta Dental of California", frozenset({"77777", "DDICA"}))
DELTA_IL = Payer("LEOMO", "05030", "Delta Dental Illinois", frozenset({"05030", "47589"}))
GUARDIAN = Payer("GRDN1", "64246", "Guardian", frozenset({"64246"}))
MEDICAL = Payer("MEDIC", "62308", "Cigna Medical Only", frozenset({"62308"}), dental=False)


class MatchingTests(unittest.TestCase):
    def test_a_carrier_is_matched_by_its_exact_electronic_id_whatever_it_is_called(self):
        found = match(Carrier("CIGNA DENTAL PPO (old)", " 62308 "), by_id=[CIGNA, CIGNA_DENTAL], by_name=[DELTA_CA])
        self.assertEqual((found.state, found.payer, found.by), (MATCHED, CIGNA, BY_ID))

    def test_an_insurers_old_id_still_matches_it(self):
        found = match(Carrier("Met Life", "65978"), by_id=[METLIFE], by_name=[])
        self.assertEqual((found.payer, found.by), (METLIFE, BY_ID))
        self.assertEqual(match(Carrier("x", "cx030"), by_id=[METLIFE], by_name=[]).payer, METLIFE)  # case aside

    def test_an_id_that_only_begins_another_insurers_is_not_that_insurer(self):
        # The search returns Cigna Dental (62308D) for 62308: not the same id.
        found = match(Carrier("Some Plan", "62308"), by_id=[CIGNA_DENTAL], by_name=[])
        self.assertEqual((found.state, found.payer), (TO_CHOOSE, None))
        self.assertEqual(found.offered, (CIGNA_DENTAL,))

    def test_a_leading_zero_is_part_of_the_id(self):
        self.assertEqual(match(Carrier("Delta", "05030"), by_id=[DELTA_IL], by_name=[]).payer, DELTA_IL)
        self.assertIsNone(match(Carrier("Delta", "5030"), by_id=[DELTA_IL], by_name=[]).payer)

    def test_an_id_two_insurers_share_goes_to_the_one_with_the_carriers_name(self):
        twin = Payer("TWIN1", "99001", "Harbor Dental", frozenset({"99001", "62308"}))
        found = match(Carrier("cigna", "62308"), by_id=[twin, CIGNA], by_name=[])
        self.assertEqual((found.state, found.payer, found.by), (MATCHED, CIGNA, BY_ID))
        unsure = match(Carrier("Our PPO", "62308"), by_id=[twin, CIGNA], by_name=[])
        self.assertEqual((unsure.state, unsure.payer, unsure.offered), (TO_CHOOSE, None, (twin, CIGNA)))

    def test_without_an_id_the_exact_name_matches(self):
        found = match(Carrier("delta dental of  california", ""), by_id=[], by_name=[DELTA_IL, DELTA_CA])
        self.assertEqual((found.state, found.payer, found.by), (MATCHED, DELTA_CA, BY_NAME))
        other_name = match(Carrier("Cigna HealthCare", ""), by_id=[], by_name=[CIGNA, CIGNA_DENTAL])
        self.assertEqual(other_name.payer, CIGNA)
        ampersand = Payer("AB", "1", "Smith & Jones Dental")
        self.assertEqual(match(Carrier("Smith and Jones Dental", ""), by_id=[], by_name=[ampersand]).payer, ampersand)

    def test_a_name_several_go_by_is_the_one_whose_own_name_it_is(self):
        # Seen live 2026-12-17: Loyal American lists "Cigna" among its other names.
        loyal = Payer("LALMS1", "LALMS", "Loyal American Life Insurance Company", frozenset({"LALMS"}), frozenset({"Cigna"}))
        found = match(Carrier("CIGNA", ""), by_id=[], by_name=[loyal, CIGNA])
        self.assertEqual((found.state, found.payer, found.by), (MATCHED, CIGNA, BY_NAME))
        # Nobody's own name ("DentaQuest" is three companies' other name), or two with the same own name: a person chooses.
        advantage = Payer("ADV", "93524", "Advantage Dental", frozenset({"93524"}), frozenset({"DentaQuest"}))
        northwest = Payer("NWD", "93525", "Northwest Dental Services", frozenset({"93525"}), frozenset({"DentaQuest"}))
        found = match(Carrier("DentaQuest", ""), by_id=[], by_name=[advantage, northwest])
        self.assertEqual((found.state, found.payer, found.offered), (TO_CHOOSE, None, (advantage, northwest)))
        twin = Payer("CIG2", "99999", "Cigna", frozenset({"99999"}))
        self.assertEqual(match(Carrier("Cigna", ""), by_id=[], by_name=[CIGNA, twin, loyal]).state, TO_CHOOSE)

    def test_an_id_several_share_and_a_name_several_go_by_is_the_one_whose_own_name_it_is(self):
        loyal = Payer("LALMS1", "LALMS", "Loyal American Life Insurance Company", frozenset({"62308"}), frozenset({"Cigna"}))
        found = match(Carrier("Cigna", "62308"), by_id=[loyal, CIGNA], by_name=[])
        self.assertEqual((found.state, found.payer, found.by), (MATCHED, CIGNA, BY_ID))
        found = match(Carrier("Some Other Name", "62308"), by_id=[loyal, CIGNA], by_name=[])
        self.assertEqual((found.state, found.offered), (TO_CHOOSE, (loyal, CIGNA)))

    def test_a_name_that_is_only_close_is_for_a_person_to_choose(self):
        # What Stedi really returns for "Delta Dental": its nearest, none of them that name.
        found = match(Carrier("Delta Dental", ""), by_id=[], by_name=[DELTA_CA, DELTA_IL])
        self.assertEqual((found.state, found.payer, found.offered), (TO_CHOOSE, None, (DELTA_CA, DELTA_IL)))

    def test_an_id_no_insurer_has_falls_back_to_the_name(self):
        found = match(Carrier("Delta Dental of California", "ZZ999"), by_id=[CIGNA], by_name=[DELTA_CA])
        self.assertEqual((found.payer, found.by), (DELTA_CA, BY_NAME))

    def test_the_order_of_the_search_decides_nothing(self):
        # A name the clearinghouse never heard of still returns its nearest hundred.
        found = match(Carrier("Out of Network Insurance", ""), by_id=[], by_name=[CIGNA, METLIFE, DELTA_CA])
        self.assertEqual((found.state, found.payer), (TO_CHOOSE, None))
        self.assertEqual(found.offered, (CIGNA, METLIFE, DELTA_CA))

    def test_nothing_returned_is_not_found(self):
        self.assertEqual(match(Carrier("Nobody", "000"), by_id=[], by_name=[]), insurer_rule.Match(NOT_FOUND))
        self.assertEqual(match(Carrier("", ""), by_id=[CIGNA], by_name=[CIGNA]).state, TO_CHOOSE)

    def test_an_insurer_without_dental_plans_is_never_matched_or_offered(self):
        found = match(Carrier("Cigna Medical Only", "62308"), by_id=[MEDICAL], by_name=[MEDICAL])
        self.assertEqual((found.state, found.offered), (NOT_FOUND, ()))
        self.assertEqual(match(Carrier("x", "62308"), by_id=[MEDICAL, CIGNA], by_name=[]).payer, CIGNA)

    def test_at_most_five_are_offered_each_once(self):
        many = [Payer(f"R{n}", str(n), f"Plan {n}") for n in range(9)]
        found = match(Carrier("Plan", ""), by_id=[], by_name=many + many)
        self.assertEqual([payer.ref for payer in found.offered], ["R0", "R1", "R2", "R3", "R4"])
        # The search by id and the search by name return the same insurer: it is offered once.
        found = match(Carrier("Unknown Dental", "ZZ999"), by_id=[CIGNA, METLIFE], by_name=[METLIFE, CIGNA, DELTA_CA])
        self.assertEqual((found.state, found.offered), (TO_CHOOSE, (CIGNA, METLIFE, DELTA_CA)))


def payer_item(ref="HGJLR", payer_id="62308", name="Cigna", *, aliases=("62308", "SX071"), names=("CIGNA",),
               coverage=("dental", "medical"), checks="SUPPORTED", **more) -> dict:
    return {"score": 33600.0, "matches": {"aliases": ["<b>62308</b>"]},
            "payer": {"stediId": ref, "primaryPayerId": payer_id, "displayName": name, "aliases": list(aliases),
                      "names": list(names), "coverageTypes": list(coverage), "avatarUrl": "https://…",
                      "transactionSupport": {"eligibilityCheck": checks, "claimStatus": "SUPPORTED"}, **more}}


class StediPayerSearchTests(Served):
    async def test_the_search_asks_stedi_for_dental_insurers_by_an_id_or_a_name(self):
        self.replies(200, {"items": [payer_item()], "stats": {"total": 1}})
        found = await StediEligibility().find_payers("  Delta   Dental of CA ")
        (request,) = self.requests
        self.assertEqual((request.method, request.url.path), ("GET", "/2024-04-01/payers/search"))
        self.assertEqual(dict(request.url.params), {"query": "Delta Dental of CA", "coverageTypes": "dental", "pageSize": "20"})
        self.assertEqual(request.headers["authorization"], "test_key_123")
        self.assertEqual(found, [Payer("HGJLR", "62308", "Cigna", frozenset({"62308", "SX071"}), frozenset({"CIGNA"}),
                                       dental=True, checks=CHECKS_SUPPORTED)])

    async def test_an_empty_query_asks_nothing(self):
        self.assertEqual(await StediEligibility().find_payers("   "), [])
        self.assertEqual(self.requests, [])

    async def test_a_person_waiting_gets_one_short_try(self):
        self.replies(503, {})
        with self.assertRaises(ProviderUnavailable):
            await StediEligibility().find_payers("Cigna", waiting=True)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].extensions["timeout"]["read"], 8.0)

    async def test_the_registry_hands_out_the_insurer_list(self):
        self.assertIsInstance(eligibility_registry.payer_directory(), PayerDirectory)

    def test_whether_checks_can_be_carried_is_read_and_an_unknown_word_is_no(self):
        cases = {"SUPPORTED": CHECKS_SUPPORTED, "ENROLLMENT_REQUIRED": CHECKS_NEED_ENROLMENT,
                 "NOT_SUPPORTED": CHECKS_NOT_SUPPORTED, "SOMETHING_NEW": CHECKS_NOT_SUPPORTED, None: CHECKS_NOT_SUPPORTED}
        for word, checks in cases.items():
            with self.subTest(word=word):
                self.assertEqual(read_payers({"items": [payer_item(checks=word)]})[0].checks, checks)
        no_support = payer_item()
        del no_support["payer"]["transactionSupport"]
        self.assertEqual(read_payers({"items": [no_support]})[0].checks, CHECKS_NOT_SUPPORTED)

    def test_an_insurer_without_dental_plans_is_marked(self):
        self.assertFalse(read_payers({"items": [payer_item(coverage=("medical", "vision"))]})[0].dental)
        self.assertTrue(read_payers({"items": [payer_item(coverage=("Dental",))]})[0].dental)

    def test_the_order_stedi_sent_is_kept(self):
        items = [payer_item("A1", "1", "First"), payer_item("B2", "2", "Second"), payer_item("C3", "3", "Third")]
        self.assertEqual([payer.ref for payer in read_payers({"items": items})], ["A1", "B2", "C3"])
        self.assertEqual(read_payers({"items": [], "stats": {"total": 0}}), [])

    def test_a_search_answer_stedi_does_not_document_is_never_read_as_nothing_found(self):
        shapes = {"null": None, "a list": [payer_item()], "no items": {"stats": {}}, "items not a list": {"items": {}},
                  "an item that is no insurer": {"items": ["Cigna"]}, "no payer": {"items": [{"score": 1}]},
                  "no id": {"items": [payer_item(payer_id="")]}, "no reference": {"items": [payer_item(ref=None)]},
                  "no name": {"items": [payer_item(name=" ")]}}
        for name, body in shapes.items():
            with self.subTest(name), self.assertRaises(UnexpectedAnswer):
                read_payers(body)


def plan(**fields) -> dict:
    """One row of GET /familymodules/{PatNum}/Insurance, as Open Dental's documentation prints it."""
    row = {"PatNum": 13, "InsSubNum": 7, "Subscriber": 13, "subscriber": "John Wilkins", "SubscriberID": "987654",
           "SubscNote": "", "PatPlanNum": 18, "Ordinal": 1, "ordinal": "Primary", "IsPending": "false",
           "Relationship": "Self", "PatID": "", "CarrierNum": 9, "CarrierName": "Metlife Dental", "PlanNum": 11,
           "GroupName": "", "GroupNum": "G189614", "PlanNote": "", "FeeSched": 0, "feeSchedule": "", "PlanType": "p",
           "planType": "PPO Percentage", "CopayFeeSched": 0, "EmployerNum": 2, "employer": "Happy Dental",
           "IsMedical": "false", "BenefitPeriod": "Calendar Year", "Benefits": [], "InsuranceHistory": []}
    return {**row, **fields}


class InsurerToolTests(Served):
    """tools.eligibility insurer: which insurer a dental system's carrier is taken for, by the
    search and the rule a real check uses."""

    async def run_tool(self, *argv):
        import asyncio
        from tools import eligibility as tool

        def run():  # main() runs its own event loop, as from a shell
            with patch("builtins.print") as printed:
                code = tool.main(list(argv))
            return code, "\n".join(" ".join(str(part) for part in call.args) for call in printed.call_args_list)
        return await asyncio.to_thread(run)

    def serves(self, by_query: dict[str, list[dict]]):
        self.reply = lambda request: httpx.Response(200, json={"items": by_query.get(request.url.params["query"], [])})

    async def test_a_carrier_with_an_id_is_searched_by_both_and_matched_by_its_id(self):
        metlife = payer_item("KNDAF", "10134", "MetLife Dental Family", aliases=("10134", "65978"), names=("MetLife",))
        self.serves({"65978": [metlife], "Metlife": [payer_item(), metlife]})
        code, said = await self.run_tool("insurer", "Metlife", "--id", "65978")
        self.assertEqual((code, [request.url.params["query"] for request in self.requests]), (0, ["65978", "Metlife"]))
        self.assertTrue(all(request.method == "GET" for request in self.requests))  # a search: no question is asked
        self.assertIn('"Metlife", electronic id 65978', said)
        self.assertIn("matched by its electronic id to MetLife Dental Family (id 10134; checks can be sent)", said)
        self.assertNotIn("test_key_123", said)

    async def test_a_name_alone_matches_only_exactly(self):
        delta = payer_item("QNJCP", "77777", "Delta Dental of California", aliases=("77777",), names=())
        illinois = payer_item("LEOMO", "05030", "Delta Dental Illinois", aliases=("05030",), names=())
        self.serves({"Delta Dental of California": [illinois, delta], "Delta Dental": [delta, illinois]})
        code, said = await self.run_tool("insurer", "Delta Dental of California")
        self.assertEqual((code, len(self.requests)), (0, 1))
        self.assertIn("no electronic id", said)
        self.assertIn("matched by its exact name to Delta Dental of California (id 77777", said)
        code, said = await self.run_tool("insurer", "Delta Dental")
        self.assertEqual(code, 0)
        self.assertIn("cannot tell which insurer this is", said)
        self.assertIn("1. Delta Dental of California (id 77777", said)
        self.assertIn("2. Delta Dental Illinois (id 05030", said)

    async def test_an_insurer_checks_cannot_be_sent_to_says_so(self):
        self.serves({"Guardian": [payer_item("GRDN1", "64246", "Guardian", aliases=("64246",), names=(),
                                             checks="ENROLLMENT_REQUIRED")]})
        code, said = await self.run_tool("insurer", "Guardian")
        self.assertEqual(code, 0)
        self.assertIn("checks need the clinic enrolled with the insurer first", said)
        self.assertIn("No paid question would be sent", said)

    async def test_nothing_found_a_search_that_is_down_and_no_key(self):
        self.serves({})
        self.assertIn("returned no dental insurer", (await self.run_tool("insurer", "Zzyzx Mutual"))[1])
        self.replies(503, {})
        code, said = await self.run_tool("insurer", "Cigna")
        self.assertEqual(code, 1)
        self.assertIn("did not answer", said)
        self.assertIn("Nothing was decided", said)
        self.requests.clear()
        with patch.object(settings, "stedi_api_key", ""):
            code, said = await self.run_tool("insurer", "Cigna")
        self.assertEqual((code, self.requests), (1, []))
        self.assertIn("STEDI_API_KEY is empty", said)


class OpenDentalInsuranceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.get_patient_insurance = AsyncMock(return_value=[plan()])
        self.client.get_carrier = AsyncMock(return_value={
            "CarrierNum": 9, "CarrierName": "Metlife Dental ", "Address": "42960 Random Road", "City": "Harrington",
            "State": "PA", "Zip": "52482", "Phone": "(503)456-8910", "ElectID": " 65978", "NoSendElect": "SendElect",
            "IsHidden": "false"})
        self.system = OpenDentalPractice(self.client)

    def test_open_dental_is_a_system_insurance_can_be_read_from(self):
        self.assertIsInstance(self.system, PracticeInsurance)
        self.assertIsInstance(self.system, PracticeCarriers)  # an insurer's electronic id is on its own record
        self.assertTrue(practice_registry.reads_insurance("opendental"))

    async def test_a_plan_the_patient_holds(self):
        (coverage,) = await self.system.coverages(13)
        self.client.get_patient_insurance.assert_awaited_once_with(13)
        self.assertEqual(coverage, CoverageOnFile(
            coverage_id=18, order=1, medical=False, carrier_id=9, carrier_name="Metlife Dental", member_id="987654",
            own_member_id=True, policyholder_id=13, relationship=None, group_number="G189614", pending=False))

    async def test_a_plan_someone_else_holds(self):
        self.client.get_patient_insurance.return_value = [plan(Subscriber=10, subscriber="Eve Wilkins",
                                                               SubscriberID="541147842", Relationship="Child")]
        (coverage,) = await self.system.coverages(13)
        self.assertEqual((coverage.member_id, coverage.own_member_id, coverage.policyholder_id, coverage.relationship),
                         ("541147842", False, 10, rule.CHILD))

    async def test_each_relationship_open_dental_has_in_the_insurers_words(self):
        cases = {"Spouse": rule.SPOUSE, "Child": rule.CHILD, "LifePartner": rule.OTHER_ADULT,
                 "SignifOther": rule.OTHER_ADULT, "Employee": OTHER_RELATIONSHIP, "HandicapDep": OTHER_RELATIONSHIP,
                 "InjuredPlaintiff": OTHER_RELATIONSHIP, "Dependant": OTHER_RELATIONSHIP, "Dependent": OTHER_RELATIONSHIP,
                 "": OTHER_RELATIONSHIP, "Self": None}
        for word, relationship in cases.items():
            with self.subTest(word=word):
                self.client.get_patient_insurance.return_value = [plan(Subscriber=10, Relationship=word)]
                (coverage,) = await self.system.coverages(13)
                self.assertEqual(coverage.relationship, relationship)

    async def test_the_patients_own_member_id_goes_before_the_subscribers(self):
        # PatID: "Optional patient ID which overrides Subscriber ID on eclaims".
        self.client.get_patient_insurance.return_value = [plan(Subscriber=10, Relationship="Spouse", PatID=" W123-02 ")]
        (coverage,) = await self.system.coverages(13)
        self.assertEqual((coverage.member_id, coverage.own_member_id, coverage.relationship),
                         ("W123-02", True, rule.SPOUSE))

    async def test_plans_come_primary_first_with_medical_and_pending_marked(self):
        self.client.get_patient_insurance.return_value = [
            plan(PatPlanNum=30, Ordinal=2, IsMedical="true", CarrierName="Aetna Medical"),
            plan(PatPlanNum=31, Ordinal=1, IsPending="true")]
        first, second = await self.system.coverages(13)
        self.assertEqual((first.coverage_id, first.order, first.medical, first.pending), (31, 1, False, True))
        self.assertEqual((second.coverage_id, second.order, second.medical, second.pending), (30, 2, True, False))

    async def test_no_plans_and_a_patient_open_dental_does_not_have_are_both_none(self):
        self.client.get_patient_insurance.return_value = []
        self.assertEqual(await self.system.coverages(13), [])
        self.client.get_patient_insurance.side_effect = NotFound("no such patient")
        self.assertEqual(await self.system.coverages(13), [])

    async def test_an_answer_open_dental_does_not_document_is_never_read_as_no_insurance(self):
        for answer in (None, {"PatPlanNum": 18}, ["Primary"], [plan(PatPlanNum=None)], [plan(PatPlanNum="18.5")]):
            with self.subTest(answer=answer):
                self.client.get_patient_insurance.return_value = answer
                with self.assertRaises(UnexpectedAnswer):
                    await self.system.coverages(13)

    async def test_a_plan_with_parts_missing_is_still_read(self):
        self.client.get_patient_insurance.return_value = [{"PatPlanNum": 18, "CarrierNum": 0, "Subscriber": 0}]
        (coverage,) = await self.system.coverages(13)
        self.assertEqual(coverage, CoverageOnFile(
            coverage_id=18, order=1, medical=False, carrier_id=None, carrier_name="", member_id="",
            own_member_id=False, policyholder_id=None, relationship=OTHER_RELATIONSHIP))

    async def test_a_carrier_with_its_electronic_id(self):
        self.assertEqual(await self.system.carrier(9), InsuranceCarrier(carrier_id=9, name="Metlife Dental", payer_id="65978"))
        self.client.get_carrier.assert_awaited_once_with(9)

    async def test_a_carrier_without_one_and_a_carrier_that_is_gone(self):
        self.client.get_carrier.return_value = {"CarrierNum": 9, "CarrierName": "Out of Network Insurance", "ElectID": ""}
        self.assertEqual((await self.system.carrier(9)).payer_id, "")
        self.client.get_carrier.side_effect = NotFound("no such carrier")
        self.assertIsNone(await self.system.carrier(9))

    async def test_another_carriers_row_is_refused(self):
        for answer in ({"CarrierNum": 10, "CarrierName": "Other"}, [{"CarrierNum": 9}], None):
            with self.subTest(answer=answer):
                self.client.get_carrier.return_value = answer
                with self.assertRaises(UnexpectedAnswer):
                    await self.system.carrier(9)

    async def test_the_client_reads_the_documented_addresses(self):
        from app.integrations.practice.opendental.client import openDentalApi
        api = openDentalApi(MagicMock(id=uuid4(), is_disabled=False, clinic_number=3, dso_id=None, dso=None),
                            {"developer_key": "d", "customer_key": "c"})
        api._request = AsyncMock(return_value=[])
        await api.get_patient_insurance(13)
        await api.get_carrier(9)
        self.assertEqual([call.args for call in api._request.await_args_list],
                         [("GET", "/familymodules/13/Insurance"), ("GET", "/carriers/9")])


def listed(coverage_id=501, *, patient_id=77, plan_id=9001, priority=0, relation="self", kind="dental",
           member_id="W1234 5678", active=True, **more) -> dict:
    """A row of NexHealth's GET /insurance_coverages, as its sandbox sends it."""
    return {"id": coverage_id, "patient_id": patient_id, "plan_id": plan_id, "priority": priority,
            "subscription_relation": relation, "insurance_type": kind, "subscriber_num": member_id, "active": active,
            "effective_date": "2026-01-01", "expiration_date": "2026-12-31", "updated_at": "2026-12-01T10:00:00.000Z",
            **more}


def plan_row(plan_id=9001, name="Guardian", payer_id="64246", **more) -> dict:
    """A row of GET /insurance_plans/{id}."""
    return {"id": plan_id, "name": name, "payer_id": payer_id, "group_num": "931970", "employer_name": "Kuhic and Sons",
            "address": "1 Main St", "address2": None, "city": "Salem", "state": "OR", "zip_code": "97301",
            "country_code": "US", "foreign_id": "opaque", "updated_at": "2026-12-01T10:00:00.000Z", "deleted_at": None,
            **more}


class FakeInstalledClient:
    """Stands in for NexHealthApi: the three insurance reads, counting what was asked."""

    def __init__(self):
        self.listed: dict[int, list[dict]] = {}
        self.plans: dict[int, dict] = {9001: plan_row()}
        self.subscribers: dict[int, dict | None] = {}
        self.people: dict[int, dict] = {}
        self.asked: list[tuple] = []

    async def patient(self, patient_id):
        self.asked.append(("patient", patient_id))
        if patient_id not in self.people:
            raise NotFound("no such patient")
        return dict(self.people[patient_id])

    async def insurance_coverages(self, patient_id):
        self.asked.append(("coverages", patient_id))
        if patient_id not in self.listed:
            raise NotFound("no such patient")
        return [dict(row) for row in self.listed[patient_id]]

    async def insurance_coverage(self, coverage_id):
        self.asked.append(("coverage", coverage_id))
        if coverage_id not in self.subscribers:
            raise NotFound("no such coverage")
        row = next(row for rows in self.listed.values() for row in rows if row["id"] == coverage_id)
        return {**row, "subscriber": self.subscribers[coverage_id]}

    async def insurance_plan(self, plan_id):
        self.asked.append(("plan", plan_id))
        if plan_id not in self.plans:
            raise NotFound("no such plan")
        return dict(self.plans[plan_id])


class InstalledSystemsInsuranceTests(unittest.IsolatedAsyncioTestCase):
    """Dentrix, Dentrix Enterprise and Eaglesoft: a patient's insurance, read through NexHealth.
    The rows are shaped as its sandbox sent them on 2026-12-17."""

    def setUp(self):
        self.client = FakeInstalledClient()
        self.system = DentrixPractice(self.client, tz=timezone.utc, dentists={})

    def test_all_four_dental_systems_are_ones_insurance_can_be_read_from(self):
        self.assertIsInstance(self.system, PracticeInsurance)
        self.assertNotIsInstance(self.system, PracticeCarriers)  # its plans carry the insurer's id themselves
        for provider in ("opendental", "dentrix", "eaglesoft", "dentrix_enterprise"):
            with self.subTest(provider=provider):
                self.assertTrue(practice_registry.reads_insurance(provider))
        for provider in ("", "unknown"):
            self.assertFalse(practice_registry.reads_insurance(provider))

    async def test_a_plan_the_patient_holds(self):
        self.client.listed[77] = [listed()]
        (coverage,) = await self.system.coverages(77)
        self.assertEqual(coverage, CoverageOnFile(
            coverage_id=501, order=0, medical=False, carrier_id=insurer_ref("Guardian", "64246"), carrier_name="Guardian",
            member_id="W1234 5678", own_member_id=True, policyholder_id=77, relationship=None, group_number="931970",
            pending=False, carrier_payer_id="64246"))
        # The list and the plan: who holds it is already known, so the patient's row is not read again.
        self.assertEqual(self.client.asked, [("coverages", 77), ("plan", 9001)])

    async def test_a_plan_someone_else_holds_names_its_policyholder(self):
        self.client.listed[77] = [listed(relation="child")]
        self.client.subscribers[501] = {"id": 40, "name": "Eve Dent", "date_of_birth": "1980-07-04"}
        (coverage,) = await self.system.coverages(77)
        self.assertEqual((coverage.policyholder_id, coverage.relationship, coverage.own_member_id, coverage.member_id),
                         (40, rule.CHILD, False, "W1234 5678"))
        self.assertEqual(self.client.asked, [("coverages", 77), ("plan", 9001), ("coverage", 501)])

    async def test_each_relationship_in_the_insurers_words(self):
        cases = {"spouse": rule.SPOUSE, "child": rule.CHILD, "life_partner": rule.OTHER_ADULT,
                 "signif_other": rule.OTHER_ADULT, "employee": OTHER_RELATIONSHIP, "handicap_dep": OTHER_RELATIONSHIP,
                 "injured_plaintiff": OTHER_RELATIONSHIP, "dependent": OTHER_RELATIONSHIP, "other": OTHER_RELATIONSHIP,
                 "SPOUSE ": rule.SPOUSE, "": OTHER_RELATIONSHIP, None: OTHER_RELATIONSHIP}
        self.client.subscribers[501] = {"id": 40, "name": "Eve Dent", "date_of_birth": "1980-07-04"}
        for relation, expected in cases.items():
            with self.subTest(relation=relation):
                self.client.listed[77] = [listed(relation=relation)]
                (coverage,) = await self.system.coverages(77)
                self.assertEqual((coverage.relationship, coverage.own_member_id), (expected, False))

    async def test_a_patient_who_is_the_policyholder_holds_the_plan_whatever_the_relationship_says(self):
        # The sandbox's second plans: "employee", with the patient as its own subscriber.
        self.client.listed[77] = [listed(relation="employee")]
        self.client.subscribers[501] = {"id": 77, "name": "Elephant Dent", "date_of_birth": "1984-02-29"}
        (coverage,) = await self.system.coverages(77)
        self.assertEqual((coverage.relationship, coverage.own_member_id, coverage.policyholder_id), (None, True, 77))

    async def test_a_policyholder_nexhealth_does_not_name_is_left_empty(self):
        for subscriber in (None, {}, {"id": "abc"}, "Eve Dent"):
            with self.subTest(subscriber=subscriber):
                self.client.listed[77] = [listed(relation="spouse")]
                self.client.subscribers[501] = subscriber
                (coverage,) = await self.system.coverages(77)
                self.assertEqual((coverage.policyholder_id, coverage.relationship), (None, rule.SPOUSE))
        del self.client.subscribers[501]  # the patient's row on the plan went between the two reads
        (coverage,) = await self.system.coverages(77)
        self.assertIsNone(coverage.policyholder_id)

    async def test_plans_come_primary_first_and_one_without_a_priority_last(self):
        self.client.plans[9002] = plan_row(9002, "Cigna", "62308")
        self.client.listed[77] = [listed(503, priority=None), listed(502, priority=1, plan_id=9002), listed(501, priority=0)]
        self.assertEqual([c.coverage_id for c in await self.system.coverages(77)], [501, 502, 503])
        # Two of them are the same plan: it is read once.
        self.assertEqual(sorted(self.client.asked), [("coverages", 77), ("plan", 9001), ("plan", 9002)])

    async def test_a_plan_that_is_not_dental_is_marked_and_nothing_more_is_read_about_it(self):
        self.client.listed[77] = [listed(501, kind="medical", priority=0), listed(502, kind="vision", priority=1),
                                  listed(503, kind=None, priority=2), listed(504, kind=" Dental", priority=3)]
        coverages = await self.system.coverages(77)
        self.assertEqual([c.medical for c in coverages], [True, True, False, False])
        self.assertEqual((coverages[0].carrier_id, coverages[0].carrier_name), (None, ""))
        self.assertEqual(self.client.asked, [("coverages", 77), ("plan", 9001)])

    async def test_a_plan_no_longer_active_and_another_patients_row_are_left_out(self):
        self.client.listed[77] = [listed(501, active=False), listed(502, patient_id=78), listed(503, patient_id=None),
                                  listed(504, active=None)]
        self.assertEqual([c.coverage_id for c in await self.system.coverages(77)], [504])

    async def test_a_patient_nexhealth_does_not_have_and_one_without_plans_are_both_none(self):
        self.assertEqual(await self.system.coverages(404), [])
        self.client.listed[77] = []
        self.assertEqual(await self.system.coverages(77), [])

    async def test_every_plan_of_one_insurer_is_the_same_insurer_to_a_clinic(self):
        # Each employer's plan repeats the insurer: a clinic is asked about it once, not per employer.
        self.client.plans[9002] = plan_row(9002, " GUARDIAN ", "64246", employer_name="Weber LLC", group_num="5")
        self.client.plans[9003] = plan_row(9003, "Guardian", "99999")
        self.client.plans[9004] = plan_row(9004, "Guardian Life", "64246")
        self.client.listed[77] = [listed(500 + n, plan_id=9000 + n, priority=n) for n in (1, 2, 3, 4)]
        first, same, other_id, other_name = await self.system.coverages(77)
        self.assertEqual(first.carrier_id, same.carrier_id)
        self.assertEqual(len({first.carrier_id, other_id.carrier_id, other_name.carrier_id}), 3)
        self.assertEqual((same.carrier_name, same.carrier_payer_id, same.group_number), ("GUARDIAN", "64246", "5"))
        self.assertLessEqual(len(first.carrier_id), 40)  # it is kept in clinic_insurers.carrier_ref

    async def test_a_plan_that_is_gone_or_names_no_insurer_has_no_insurer(self):
        self.client.plans[9002] = plan_row(9002, "", None)
        self.client.listed[77] = [listed(501, plan_id=8888), listed(502, plan_id=9002, priority=1),
                                  listed(503, plan_id=None, priority=2)]
        coverages = await self.system.coverages(77)
        self.assertEqual([(c.carrier_id, c.carrier_name, c.carrier_payer_id) for c in coverages], [(None, "", "")] * 3)
        self.client.plans[9003] = plan_row(9003, "Guardian", None)  # a name without an electronic id is an insurer
        self.client.listed[77] = [listed(501, plan_id=9003)]
        (coverage,) = await self.system.coverages(77)
        self.assertEqual((coverage.carrier_id, coverage.carrier_payer_id), (insurer_ref("Guardian", ""), ""))

    async def test_an_answer_nexhealth_does_not_document_is_never_read_as_no_insurance(self):
        self.client.listed[77] = [listed(coverage_id=None)]
        with self.assertRaises(UnexpectedAnswer):
            await self.system.coverages(77)
        self.client.listed[77] = [listed()]
        self.client.plans[9001] = plan_row(7777)  # another plan than the one asked for
        with self.assertRaises(UnexpectedAnswer):
            await self.system.coverages(77)
        self.client.plans[9001] = plan_row()
        self.client.listed[77] = [listed(relation="child")]
        self.client.insurance_coverage = AsyncMock(return_value={**listed(999), "subscriber": {"id": 40}})
        with self.assertRaises(UnexpectedAnswer):
            await self.system.coverages(77)

    async def test_a_failure_to_reach_it_is_never_read_as_no_insurance(self):
        self.client.insurance_coverages = AsyncMock(side_effect=ProviderUnavailable("down"))
        with self.assertRaises(ProviderUnavailable):
            await self.system.coverages(77)

    async def test_the_client_reads_the_documented_addresses(self):
        from types import SimpleNamespace
        from app.integrations.practice.nexhealth import client as nexhealth_client
        from app.integrations.practice.nexhealth.client import NexHealthApi
        api = NexHealthApi(SimpleNamespace(id=uuid4(), is_disabled=False), {"subdomain": "green", "location_id": "361482"},
                           system="Dentrix")
        answers = [{"code": True, "data": [listed()], "page_info": {"has_next_page": False}},
                   {"code": True, "data": {**listed(), "subscriber": {"id": 77}}},
                   {"code": True, "data": plan_row()}]
        with patch.object(nexhealth_client, "_token", AsyncMock(return_value="t")), \
             patch.object(nexhealth_client, "call_provider", AsyncMock(side_effect=answers)) as call:
            self.assertEqual([row["id"] for row in await api.insurance_coverages(77)], [501])
            self.assertEqual((await api.insurance_coverage(501))["subscriber"], {"id": 77})
            self.assertEqual((await api.insurance_plan(9001))["payer_id"], "64246")
        sent = [(c.kwargs["method"], c.kwargs["url"].split(".info")[-1], c.kwargs["params"]) for c in call.await_args_list]
        self.assertEqual(sent, [
            ("GET", "/insurance_coverages", {"subdomain": "green", "patient_id": 77, "per_page": 50}),
            ("GET", "/insurance_coverages/501", {"subdomain": "green"}),
            ("GET", "/insurance_plans/9001", {"subdomain": "green"})])

    async def test_a_list_that_is_cut_off_or_not_a_list_is_never_read_as_whole(self):
        from types import SimpleNamespace
        from app.integrations.practice.nexhealth import client as nexhealth_client
        from app.integrations.practice.nexhealth.client import NexHealthApi
        api = NexHealthApi(SimpleNamespace(id=uuid4(), is_disabled=False), {"subdomain": "green", "location_id": "361482"},
                           system="Dentrix")
        cases = (({"code": True, "data": [listed()], "page_info": {"has_next_page": True, "end_cursor": "c"}}, IncompleteAnswer),
                 ({"code": True, "data": {"insurance_coverages": []}}, UnexpectedAnswer),
                 ({"code": True, "data": ["x"]}, UnexpectedAnswer))
        for answer, failure in cases:
            with self.subTest(failure=failure.__name__), \
                 patch.object(nexhealth_client, "_token", AsyncMock(return_value="t")), \
                 patch.object(nexhealth_client, "call_provider", AsyncMock(return_value=answer)), \
                 self.assertRaises(failure) as raised:
                await api.insurance_coverages(77)
            self.assertNotIn("nexhealth", str(raised.exception).lower())  # staff never read that name


class FakeDentalSystem:
    """A dental system insurance can be read from, counting what it is asked."""
    name = "Chairside Pro"

    def __init__(self):
        self.plans: dict[int, list[CoverageOnFile]] = {}
        self.people: dict[int, PatientDetails] = {}
        self.carriers: dict[int, InsuranceCarrier] = {}
        self.asked: list[tuple] = []
        self.carrier_error: Exception | None = None
        self.verified: list[tuple] = []   # (the patient's plan, the day) it was told were verified
        self.verify_errors: list[Exception] = []  # raised in turn instead, while any is left
        self.found: list = []                    # the people a search by last name answers with
        self.people_error: Exception | None = None  # raised instead, by a search and by one patient's read
        self.during = None                       # run while a person is searched for or read
        self.verifying = None                    # run while a verified day is on its way here

    async def mark_verified(self, coverage_id, on):
        if self.verifying is not None:
            await self.verifying(coverage_id, on)
        if self.verify_errors:
            raise self.verify_errors.pop(0)
        self.verified.append((coverage_id, on))

    async def coverages(self, patient_id):
        self.asked.append(("coverages", patient_id))
        return list(self.plans.get(patient_id, []))

    async def carrier(self, carrier_id):
        self.asked.append(("carrier", carrier_id))
        if self.carrier_error is not None:
            raise self.carrier_error
        return self.carriers.get(carrier_id)

    async def patient(self, patient_id):
        self.asked.append(("patient", patient_id))
        if self.during is not None:
            await self.during()
        if self.people_error is not None:
            raise self.people_error
        return self.people.get(patient_id)

    async def find_patients(self, *, last_name, birth_date):
        self.asked.append(("find_patients", last_name, birth_date))
        if self.during is not None:
            await self.during()
        if self.people_error is not None:
            raise self.people_error
        return list(self.found)


class FakeInsurerList:
    name = "fake"

    def __init__(self):
        self.answers: dict[str, list[Payer]] = {}
        self.queries: list[str] = []
        self.waited: list[bool] = []
        self.error: Exception | None = None

    async def find_payers(self, query, *, waiting=False):
        self.queries.append(query)
        self.waited.append(waiting)
        if self.error is not None:
            raise self.error
        return list(self.answers.get(query, []))


def person(patient_id, first, last, born="1984-02-29") -> PatientDetails:
    return PatientDetails(patient_id=patient_id, first_name=first, last_name=last, birth_date=born,
                          mobile_phone="555", email="")


def coverage(**fields) -> CoverageOnFile:
    base = dict(coverage_id=18, order=1, medical=False, carrier_id=9, carrier_name="Metlife Dental",
                member_id="88877788", own_member_id=True, policyholder_id=13, relationship=None)
    return CoverageOnFile(**{**base, **fields})


class WithAClinic(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        owner = Users(id=uuid4(), full_name="owner", email="owner@clinic.example", password="x")
        self.clinic = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Sunrise", clinic_number=1,
                                        clinic_timezone="UTC", integrations=connections(), owner_id=owner.id)
        self.db.add_all([owner, self.clinic])
        await self.db.commit()
        self.system, self.list = FakeDentalSystem(), FakeInsurerList()
        self.system.carriers[9] = InsuranceCarrier(9, "Metlife Dental", "65978")
        self.system.people[13] = person(13, "Elephant", "Dent")
        self.list.answers = {"65978": [METLIFE], "Metlife Dental": [METLIFE, DELTA_CA]}
        for active in (patch.object(insurance, "practice_system_for", lambda clinic: self.system),
                       patch.object(write_back, "practice_system_for", lambda clinic: self.system),
                       patch.object(insurers, "payer_directory", lambda: self.list)):
            active.start()
            self.addCleanup(active.stop)

    async def rows(self):
        return (await self.db.scalars(select(ClinicInsurer).order_by(ClinicInsurer.carrier_ref)
                                      .execution_options(populate_existing=True))).all()


class RememberedInsurersTests(WithAClinic):
    async def placed(self, carrier=None, *, now=NOW, clinic_id=None):
        row = await insurers.placed(self.db, clinic_id or self.clinic.id, carrier or self.system.carriers[9], now=now)
        await self.db.commit()
        return row

    async def test_a_new_carrier_is_looked_up_by_its_id_and_its_name_and_remembered(self):
        row = await self.placed()
        self.assertEqual(self.list.queries, ["65978", "Metlife Dental"])
        self.assertEqual((row.state, row.matched_by, row.payer_ref, row.payer_id, row.payer_name, row.payer_checks),
                         (MATCHED, BY_ID, "KNDAF", "10134", "MetLife Dental Family", CHECKS_SUPPORTED))
        self.assertEqual((row.carrier_ref, row.carrier_name, row.carrier_payer_id, row.offered, row.chosen_by),
                         ("9", "Metlife Dental", "65978", None, None))
        self.assertEqual(len(await self.rows()), 1)

    async def test_the_next_patient_with_the_same_insurer_costs_no_search(self):
        first = await self.placed()
        again = await self.placed(now=NOW + timedelta(days=400))
        self.assertEqual((again.id, len(self.list.queries), len(await self.rows())), (first.id, 2, 1))

    async def test_a_carrier_whose_insurer_the_clearinghouse_refused_is_searched_again(self):
        # The clearinghouse changed its id for the insurer, or no longer carries checks to it: a
        # matched row is otherwise never searched again.
        row = await self.placed()
        self.list.answers = {"65978": [DELTA_CA], "Metlife Dental": [DELTA_CA, METLIFE]}   # 65978 now names nobody surely
        again = await insurers.look_again(self.db, row, now=NOW + timedelta(days=3))
        await self.db.commit()
        self.assertEqual(self.list.queries, ["65978", "Metlife Dental"] * 2)
        self.assertEqual((again.id, again.state, again.payer_id), (row.id, TO_CHOOSE, None))
        self.assertEqual(again.looked_at.replace(tzinfo=timezone.utc), NOW + timedelta(days=3))
        self.assertEqual((again.carrier_ref, again.carrier_name, again.carrier_payer_id), ("9", "Metlife Dental", "65978"))

    async def test_a_persons_own_choice_is_kept_when_the_clearinghouse_refuses_it(self):
        row = await self.placed()
        row.matched_by, row.chosen_by = insurer_rule.BY_PERSON, self.clinic.owner_id
        await self.db.commit()
        self.list.answers = {}
        again = await insurers.look_again(self.db, row, now=NOW + timedelta(days=3))
        self.assertEqual((again.state, again.payer_id, again.chosen_by), (MATCHED, "10134", self.clinic.owner_id))
        self.assertEqual(len(self.list.queries), 2)     # only they can choose another: nothing is searched

    async def test_a_carrier_without_an_id_is_searched_by_name_only(self):
        self.list.answers["Delta Dental of California"] = [DELTA_IL, DELTA_CA]
        row = await self.placed(InsuranceCarrier(4, "Delta Dental of California", ""))
        self.assertEqual(self.list.queries, ["Delta Dental of California"])
        self.assertEqual((row.state, row.matched_by, row.payer_id), (MATCHED, BY_NAME, "77777"))

    async def test_a_carrier_fumisync_cannot_place_keeps_the_nearest_to_choose_from(self):
        self.list.answers["Delta Dental"] = [DELTA_CA, DELTA_IL]
        row = await self.placed(InsuranceCarrier(5, "Delta Dental", ""))
        self.assertEqual((row.state, row.matched_by, row.payer_ref, row.payer_id), (TO_CHOOSE, None, None, None))
        self.assertEqual(row.offered, [
            {"ref": "QNJCP", "payer_id": "77777", "name": "Delta Dental of California", "checks": CHECKS_SUPPORTED},
            {"ref": "LEOMO", "payer_id": "05030", "name": "Delta Dental Illinois", "checks": CHECKS_SUPPORTED}])

    async def test_one_not_placed_is_looked_up_again_after_a_day_not_before(self):
        carrier = InsuranceCarrier(6, "Harbor Mutual Dental", "HM001")
        row = await self.placed(carrier)
        self.assertEqual((row.state, len(self.list.queries)), (NOT_FOUND, 2))
        await self.placed(carrier, now=NOW + timedelta(hours=23))
        self.assertEqual(len(self.list.queries), 2)
        harbor = Payer("HARBR", "HM001", "Harbor Mutual Dental", frozenset({"HM001"}))
        self.list.answers["HM001"] = [harbor]  # the clearinghouse added it since
        row = await self.placed(carrier, now=NOW + timedelta(hours=25))
        self.assertEqual((row.state, row.payer_ref, len(self.list.queries), len(await self.rows())), (MATCHED, "HARBR", 4, 1))
        self.assertEqual(row.looked_at.replace(tzinfo=timezone.utc), NOW + timedelta(hours=25))

    async def test_a_carrier_the_clinic_corrected_is_looked_up_again(self):
        typo = InsuranceCarrier(9, "Metlife Dental", "65987")
        self.assertEqual((await self.placed(typo)).state, TO_CHOOSE)
        row = await self.placed(self.system.carriers[9], now=NOW + timedelta(minutes=5))  # the id fixed in the dental system
        self.assertEqual((row.state, row.carrier_payer_id, row.payer_ref, row.offered), (MATCHED, "65978", "KNDAF", None))
        self.list.answers["Cigna"] = [CIGNA]
        renamed = await self.placed(InsuranceCarrier(9, "Cigna", ""), now=NOW + timedelta(minutes=9))
        self.assertEqual((renamed.payer_ref, renamed.matched_by, len(await self.rows())), ("HGJLR", BY_NAME, 1))

    async def test_a_change_of_capitals_or_spacing_alone_is_not_searched_again(self):
        # The matching rule reads "Metlife Dental" and "METLIFE  DENTAL." as the same name: what was
        # decided still stands, and an insurer that could not be placed is not searched at every spelling.
        self.system.carriers[5] = InsuranceCarrier(5, "Delta Dental", "")
        self.list.answers["Delta Dental"] = [DELTA_CA, DELTA_IL]
        await self.placed(self.system.carriers[5])
        searched = len(self.list.queries)
        row = await self.placed(InsuranceCarrier(5, "DELTA  DENTAL.", " "), now=NOW + timedelta(hours=1))
        self.assertEqual((row.state, row.carrier_name, len(self.list.queries)), (TO_CHOOSE, "Delta Dental", searched))
        row = await self.placed(InsuranceCarrier(5, "Delta Dental of California", ""), now=NOW + timedelta(hours=1))
        self.assertGreater(len(self.list.queries), searched)  # another name: looked up again

    async def test_each_clinic_keeps_its_own(self):
        other = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Bayside", clinic_number=2,
                                  clinic_timezone="UTC", integrations=connections(), owner_id=self.clinic.owner_id)
        self.db.add(other)
        await self.db.commit()
        mine = await self.placed()
        theirs = await self.placed(clinic_id=other.id)
        self.assertNotEqual(mine.id, theirs.id)
        self.assertEqual({row.clinic_id for row in await self.rows()}, {self.clinic.id, other.id})

    async def test_whether_checks_can_be_carried_is_remembered(self):
        self.list.answers["65978"] = [Payer("KNDAF", "10134", "MetLife Dental Family", frozenset({"65978"}),
                                            checks=CHECKS_NEED_ENROLMENT)]
        self.assertEqual((await self.placed()).payer_checks, CHECKS_NEED_ENROLMENT)

    async def test_a_search_that_fails_saves_nothing(self):
        self.list.error = ProviderUnavailable("down")
        with self.assertRaises(ProviderUnavailable):
            await insurers.placed(self.db, self.clinic.id, self.system.carriers[9], now=NOW)
        await self.db.rollback()
        self.assertEqual(await self.rows(), [])

    async def test_a_carrier_two_runs_add_at_once_has_one_row(self):
        # The other run's row lands between this run's read and its own insert.
        original = insurers.known
        calls = []

        async def known(db, clinic_id, carrier_id):
            calls.append(carrier_id)
            if len(calls) == 1:
                found = await original(db, clinic_id, carrier_id)
                db.add(ClinicInsurer(clinic_id=clinic_id, carrier_ref=str(carrier_id), carrier_name="Metlife Dental",
                                     carrier_payer_id="65987", state=NOT_FOUND, looked_at=NOW - timedelta(days=3)))
                await db.commit()
                return found
            return await original(db, clinic_id, carrier_id)

        with patch.object(insurers, "known", known):
            row = await self.placed()
        self.assertEqual((row.state, row.payer_ref, row.carrier_payer_id), (MATCHED, "KNDAF", "65978"))
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(ClinicInsurer)), 1)


class PreparingAQuestionTests(WithAClinic):
    async def prepare(self, patient_id=13, **options):
        prepared = await insurance.prepare(self.db, self.clinic, patient_id, npi=NPI, visit_on=VISIT,
                                           reference="chk_1", now=options.pop("now", NOW), **options)
        await self.db.commit()
        return prepared

    async def test_a_patient_who_holds_the_plan_is_asked_about_by_their_own_details(self):
        self.system.plans[13] = [coverage()]
        prepared = await self.prepare()
        self.assertEqual(prepared.question, rule.Question(
            payer_id="10134", npi=NPI, member_id="88877788", policyholder=Person("Elephant", "Dent", date(1984, 2, 29)),
            patient=None, relationship=None, visit_on=VISIT, reference="chk_1"))
        self.assertEqual((prepared.finding, prepared.no_insurance, prepared.insurer, prepared.coverage.coverage_id),
                         (None, False, "Metlife Dental", 18))
        self.assertIsNone(rule.missing(prepared.question))
        self.assertEqual(self.system.asked, [("coverages", 13), ("carrier", 9), ("patient", 13)])

    async def test_no_plan_on_file_is_nothing_to_check_and_nothing_to_fix(self):
        prepared = await self.prepare()
        self.assertEqual((prepared.question, prepared.finding, prepared.no_insurance), (None, None, True))
        self.assertEqual((self.system.asked, self.list.queries, await self.rows()), ([("coverages", 13)], [], []))

    async def test_a_medical_plan_alone_is_no_dental_insurance(self):
        self.system.plans[13] = [coverage(medical=True, carrier_name="Aetna Medical")]
        self.assertTrue((await self.prepare()).no_insurance)
        self.assertEqual(self.list.queries, [])

    async def test_the_primary_dental_plan_is_the_one_asked_about(self):
        self.system.carriers[4] = InsuranceCarrier(4, "Delta Dental of California", "")
        self.list.answers["Delta Dental of California"] = [DELTA_CA]
        self.system.plans[13] = [coverage(coverage_id=20, order=1, medical=True, carrier_id=2, carrier_name="Aetna Medical"),
                                 coverage(coverage_id=22, order=3, carrier_id=9),
                                 coverage(coverage_id=21, order=2, carrier_id=4, carrier_name="Delta Dental of California",
                                          member_id="D-555")]
        prepared = await self.prepare()
        self.assertEqual((prepared.coverage.coverage_id, prepared.question.payer_id, prepared.question.member_id),
                         (21, "77777", "D-555"))
        self.assertEqual([row.carrier_ref for row in await self.rows()], ["4"])  # only that plan's insurer was looked up

    async def test_a_patient_on_someone_elses_plan_is_asked_about_as_their_dependent(self):
        self.system.people[10] = person(10, "Eve", "Dent", "1980-07-04")
        self.system.people[13] = person(13, "Sam", "Dent", "2015-03-02")
        self.system.plans[13] = [coverage(own_member_id=False, policyholder_id=10, relationship=rule.CHILD)]
        question = (await self.prepare()).question
        self.assertEqual((question.policyholder, question.patient, question.relationship, question.member_id),
                         (Person("Eve", "Dent", date(1980, 7, 4)), Person("Sam", "Dent", date(2015, 3, 2)), rule.CHILD,
                          "88877788"))
        self.assertEqual(self.system.asked[-2:], [("patient", 13), ("patient", 10)])

    async def test_a_relationship_insurers_have_no_word_for_is_left_out(self):
        self.system.people[10] = person(10, "Eve", "Dent")
        self.system.plans[13] = [coverage(own_member_id=False, policyholder_id=10, relationship=OTHER_RELATIONSHIP)]
        question = (await self.prepare()).question
        self.assertEqual((question.patient is not None, question.relationship), (True, None))

    async def test_a_dependent_with_a_member_id_of_their_own_is_asked_about_by_it(self):
        self.system.people[10] = person(10, "Eve", "Dent")
        self.system.plans[13] = [coverage(own_member_id=True, policyholder_id=10, relationship=rule.SPOUSE,
                                          member_id="W123-02")]
        question = (await self.prepare()).question
        self.assertEqual((question.policyholder.first_name, question.patient, question.member_id),
                         ("Elephant", None, "W123-02"))
        self.assertNotIn(("patient", 10), self.system.asked)  # the policyholder is not read: not asked about

    async def test_a_policyholder_missing_from_the_dental_system_is_the_front_desks_to_fix(self):
        for holder in (10, None):
            with self.subTest(holder=holder):
                self.system.plans[13] = [coverage(own_member_id=False, policyholder_id=holder, relationship=rule.CHILD)]
                prepared = await self.prepare()
                self.assertIsNone(prepared.question)
                self.assertEqual((prepared.finding.outcome, prepared.finding.reason, prepared.finding.whose,
                                  prepared.finding.fixed_by),
                                 (Outcome.TO_FIX, rule.DETAILS_MISSING, rule.POLICYHOLDER, rule.FRONT_DESK))

    async def test_what_is_missing_on_file_is_caught_before_any_paid_question(self):
        self.system.people[13] = person(13, "Elephant", "Dent", "")
        self.system.plans[13] = [coverage(member_id="")]
        question = (await self.prepare()).question
        self.assertEqual((question.member_id, question.policyholder.birth_date), ("", None))
        source = MagicMock()
        source.ask = AsyncMock()
        result = await checking.check(question, today=NOW.date(), source=source)
        self.assertEqual((result.finding.reason, result.asked), (rule.DETAILS_MISSING, False))
        source.ask.assert_not_awaited()

    async def test_an_insurer_fumisync_cannot_place_is_for_the_clinics_admin_once(self):
        self.system.carriers[5] = InsuranceCarrier(5, "Delta Dental", "")
        self.list.answers["Delta Dental"] = [DELTA_CA, DELTA_IL]
        self.system.plans[13] = [coverage(carrier_id=5, carrier_name="Delta Dental")]
        prepared = await self.prepare()
        self.assertIsNone(prepared.question)
        self.assertEqual((prepared.finding.outcome, prepared.finding.reason, prepared.finding.fixed_by, prepared.insurer),
                         (Outcome.TO_FIX, rule.INSURER_NOT_MATCHED, rule.ADMIN, "Delta Dental"))
        self.assertNotIn(("patient", 13), self.system.asked)  # nobody's details are read for a question not asked
        said = rule.words(prepared.finding, insurer=prepared.insurer, system=self.system.name, visit_on=VISIT, today=NOW.date())
        self.assertIn('"Delta Dental" in Chairside Pro', said.detail)
        self.assertEqual(said.steps[-1], "Press Check again.")
        # The next patient with that insurer, an hour later: nothing is searched or read again.
        searched, asked = len(self.list.queries), len(self.system.asked)
        again = await self.prepare(now=NOW + timedelta(hours=1))
        self.assertEqual(again.finding.reason, rule.INSURER_NOT_MATCHED)
        self.assertEqual((len(self.list.queries), self.system.asked[asked:]), (searched, [("coverages", 13)]))

    async def test_an_insurer_the_clearinghouse_cannot_check_is_not_sent_a_paid_question(self):
        for checks in (CHECKS_NEED_ENROLMENT, CHECKS_NOT_SUPPORTED):
            with self.subTest(checks=checks):
                await self.db.execute(ClinicInsurer.__table__.delete())
                self.list.answers["65978"] = [Payer("KNDAF", "10134", "MetLife Dental Family", frozenset({"65978"}),
                                                    checks=checks)]
                self.system.plans[13] = [coverage()]
                prepared = await self.prepare()
                self.assertIsNone(prepared.question)
                self.assertEqual((prepared.finding.outcome, prepared.finding.reason, prepared.finding.fixed_by),
                                 (Outcome.NOT_CHECKED, rule.INSURER_UNREACHABLE, None))

    async def test_a_plan_that_names_no_insurer_cannot_be_asked_about(self):
        self.system.plans[13] = [coverage(carrier_id=None, carrier_name="")]
        prepared = await self.prepare()
        self.assertEqual((prepared.question, prepared.finding.outcome, prepared.finding.reason),
                         (None, Outcome.NOT_CHECKED, rule.INSURER_UNKNOWN))

    async def test_a_matched_insurer_costs_the_dental_system_no_carrier_read(self):
        self.system.plans[13] = [coverage()]
        await self.prepare()
        self.system.asked.clear()
        prepared = await self.prepare(now=NOW + timedelta(days=90))
        self.assertEqual(prepared.question.payer_id, "10134")
        self.assertEqual(self.system.asked, [("coverages", 13), ("patient", 13)])
        self.assertEqual(len(self.list.queries), 2)

    async def test_a_carrier_renamed_in_the_dental_system_is_read_and_looked_up_again(self):
        self.system.plans[13] = [coverage()]
        await self.prepare()
        self.system.carriers[9] = InsuranceCarrier(9, "Cigna", "62308")
        self.list.answers["62308"] = [CIGNA]
        self.system.plans[13] = [coverage(carrier_name="Cigna")]
        prepared = await self.prepare(now=NOW + timedelta(minutes=10))
        self.assertEqual((prepared.question.payer_id, prepared.insurer, len(await self.rows())), ("62308", "Cigna", 1))

    async def test_check_again_sees_an_id_corrected_in_the_dental_system_the_same_day(self):
        # The plan names its carrier, not the carrier's electronic id: only reading the carrier shows
        # that the clinic's team entered it. A person who did, and pressed Check again, is waiting on it.
        self.system.carriers[5] = InsuranceCarrier(5, "Delta Dental", "")
        self.list.answers["Delta Dental"] = [DELTA_CA, DELTA_IL]
        self.system.plans[13] = [coverage(carrier_id=5, carrier_name="Delta Dental")]
        self.assertEqual((await self.prepare()).finding.reason, rule.INSURER_NOT_MATCHED)
        self.system.carriers[5] = InsuranceCarrier(5, "Delta Dental", "DDICA")
        self.list.answers["DDICA"] = [DELTA_CA]
        by_itself = await self.prepare(now=NOW + timedelta(minutes=10))
        self.assertEqual(by_itself.finding.reason, rule.INSURER_NOT_MATCHED)  # not read again within the day
        self.system.asked.clear()
        asked_for = await self.prepare(now=NOW + timedelta(minutes=10), waiting=True)
        self.assertEqual((asked_for.finding, asked_for.question.payer_id), (None, "77777"))
        self.assertEqual(self.system.asked, [("coverages", 13), ("carrier", 5), ("patient", 13)])
        [row] = await self.rows()
        self.assertEqual((row.state, row.matched_by, row.carrier_payer_id), (MATCHED, BY_ID, "DDICA"))

    async def test_check_again_sees_a_wrong_id_corrected_on_an_insurer_already_matched(self):
        # A wrong id typed in the dental system matched the wrong company; the member was "not found"
        # there. Corrected, a person's Check again goes to the right one.
        self.system.carriers[9] = InsuranceCarrier(9, "Metlife Dental", "62308")
        self.list.answers["62308"] = [CIGNA]
        self.system.plans[13] = [coverage()]
        self.assertEqual((await self.prepare()).question.payer_id, "62308")
        self.system.carriers[9] = InsuranceCarrier(9, "Metlife Dental", "65978")
        again = await self.prepare(now=NOW + timedelta(minutes=10), waiting=True)
        self.assertEqual((again.question.payer_id, len(await self.rows())), ("10134", 1))

    async def test_a_persons_check_on_an_unchanged_insurer_reads_the_carrier_and_searches_nothing(self):
        self.system.plans[13] = [coverage()]
        await self.prepare()
        searched = len(self.list.queries)
        self.system.asked.clear()
        prepared = await self.prepare(now=NOW + timedelta(days=3), waiting=True)
        self.assertEqual(prepared.question.payer_id, "10134")
        self.assertEqual(self.system.asked, [("coverages", 13), ("carrier", 9), ("patient", 13)])
        self.assertEqual(len(self.list.queries), searched)

    async def test_a_person_waiting_on_a_new_insurer_gets_the_short_search(self):
        # The search behind a page a person is looking at is tried once, briefly; a check FumiSync
        # makes by itself takes the usual tries.
        self.system.plans[13] = [coverage()]
        await self.prepare(waiting=True)
        self.assertEqual(self.list.waited, [True, True])
        await self.db.execute(ClinicInsurer.__table__.delete())
        await self.prepare()
        self.assertEqual(self.list.waited, [True, True, False, False])

    async def test_an_insurer_not_placed_is_read_again_by_itself_after_a_day(self):
        # Nobody pressed anything: the clinic's team entered the id in the dental system, and the
        # next visit's own check, days later, sees it.
        self.system.carriers[5] = InsuranceCarrier(5, "Delta Dental", "")
        self.list.answers["Delta Dental"] = [DELTA_CA, DELTA_IL]
        self.system.plans[13] = [coverage(carrier_id=5, carrier_name="Delta Dental")]
        await self.prepare()
        self.system.carriers[5] = InsuranceCarrier(5, "Delta Dental", "DDICA")
        self.list.answers["DDICA"] = [DELTA_CA]
        self.system.asked.clear()
        prepared = await self.prepare(now=NOW + timedelta(hours=25))
        self.assertEqual((prepared.finding, prepared.question.payer_id), (None, "77777"))
        self.assertIn(("carrier", 5), self.system.asked)

    async def test_a_plan_spelled_another_way_is_still_the_matched_insurer(self):
        self.system.plans[13] = [coverage()]
        await self.prepare()
        searched = len(self.list.queries)
        self.system.asked.clear()
        self.system.plans[13] = [coverage(carrier_name="METLIFE  DENTAL")]
        prepared = await self.prepare(now=NOW + timedelta(days=2))
        self.assertEqual(prepared.question.payer_id, "10134")
        self.assertEqual((self.system.asked, len(self.list.queries)), ([("coverages", 13), ("patient", 13)], searched))

    async def test_a_birth_date_that_is_not_a_date_is_missing_not_a_crash(self):
        for born in ("0001-01-01T00:00:00", "31/12/1984", "soon"):
            with self.subTest(born=born):
                self.system.people[13] = person(13, "Elephant", "Dent", born)
                self.system.plans[13] = [coverage()]
                question = (await self.prepare()).question
                self.assertIsNone(question.policyholder.birth_date)
                self.assertEqual(rule.missing(question).reason, rule.BIRTH_DATE_MISSING)

    async def test_a_dental_system_that_cannot_show_one_carrier_is_matched_by_the_plans_name(self):
        self.list.answers["Delta Dental of California"] = [DELTA_CA]
        for failure in (RequestRefused("no such address on this version"), NotFound("gone"), None):
            with self.subTest(failure=failure):
                await self.db.execute(ClinicInsurer.__table__.delete())
                self.system.carrier_error = failure
                self.system.carriers.pop(4, None)
                self.system.plans[13] = [coverage(carrier_id=4, carrier_name="Delta Dental of California")]
                prepared = await self.prepare()
                self.assertEqual(prepared.question.payer_id, "77777")
                (row,) = await self.rows()
                self.assertEqual((row.matched_by, row.carrier_payer_id), (BY_NAME, ""))

    async def test_a_system_with_neither_the_id_on_the_plan_nor_insurer_records_is_matched_by_name(self):
        class PlansOnly:
            name = "Chairside Lite"

            def __init__(self, inner):
                self.coverages, self.patient = inner.coverages, inner.patient
        self.list.answers["Delta Dental of California"] = [DELTA_CA]
        self.system.plans[13] = [coverage(carrier_id="k1", carrier_name="Delta Dental of California")]
        self.system = PlansOnly(self.system)
        prepared = await self.prepare()
        self.assertEqual(prepared.question.payer_id, "77777")
        [row] = await self.rows()
        self.assertEqual((row.carrier_ref, row.carrier_payer_id, row.matched_by), ("k1", "", BY_NAME))

    async def test_a_patient_the_dental_system_no_longer_has_cannot_be_asked_about(self):
        self.system.plans[13] = [coverage()]
        del self.system.people[13]
        prepared = await self.prepare()
        self.assertEqual((prepared.question, prepared.finding.reason), (None, rule.DETAILS_MISSING))

    async def test_a_dental_system_or_a_search_that_is_down_is_the_callers_to_wait_for(self):
        self.system.plans[13] = [coverage()]
        self.list.error = ProviderUnavailable("the insurer list is down")
        with self.assertRaises(ProviderUnavailable):
            await self.prepare()
        await self.db.rollback()
        self.assertEqual(await self.rows(), [])
        self.list.error = None
        self.system.coverages = AsyncMock(side_effect=ProviderUnavailable("the office's server is off"))
        with self.assertRaises(ProviderUnavailable):
            await self.prepare()

    async def test_a_dental_system_insurance_cannot_be_read_from_yet_says_so(self):
        dentrix = MagicMock(spec=["name", "patient"])
        dentrix.name = "Dentrix"
        with patch.object(insurance, "practice_system_for", lambda clinic: dentrix):
            with self.assertRaises(LookupError) as raised:
                await self.prepare()
        self.assertIn("Dentrix", str(raised.exception))



def nex_person(patient_id, first, last, born="1984-02-29") -> dict:
    """A patient as NexHealth's GET /patients/{id} sends one."""
    return {"id": patient_id, "first_name": first, "last_name": last, "email": "",
            "bio": {"date_of_birth": born, "phone_number": "555"}}


class PreparingFromAServerSystemTests(WithAClinic):
    """The same question, from a dental system whose plans carry the insurer's electronic id
    themselves (Dentrix, Dentrix Enterprise, Eaglesoft): no insurer record is read."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = FakeInstalledClient()
        self.client.people[77] = nex_person(77, "Elephant", "Dent")
        self.system = DentrixPractice(self.client, tz=timezone.utc, dentists={})
        self.list.answers = {"64246": [GUARDIAN], "Guardian": [GUARDIAN, DELTA_CA]}

    async def prepare(self, patient_id=77, **options):
        prepared = await insurance.prepare(self.db, self.clinic, patient_id, npi=NPI, visit_on=VISIT,
                                           reference="chk_1", now=options.pop("now", NOW), **options)
        await self.db.commit()
        return prepared

    async def test_a_patient_who_holds_the_plan(self):
        self.client.listed[77] = [listed()]
        prepared = await self.prepare()
        self.assertEqual(prepared.question, rule.Question(
            payer_id="64246", npi=NPI, member_id="W1234 5678", policyholder=Person("Elephant", "Dent", date(1984, 2, 29)),
            patient=None, relationship=None, visit_on=VISIT, reference="chk_1"))
        self.assertEqual((prepared.insurer, prepared.finding), ("Guardian", None))
        self.assertIsNone(rule.missing(prepared.question))
        self.assertEqual(self.client.asked, [("coverages", 77), ("plan", 9001), ("patient", 77)])
        [row] = await self.rows()
        self.assertEqual((row.carrier_ref, row.carrier_name, row.carrier_payer_id, row.state, row.matched_by),
                         (insurer_ref("Guardian", "64246"), "Guardian", "64246", MATCHED, BY_ID))

    async def test_a_child_on_a_parents_plan_is_asked_about_as_their_dependent(self):
        self.client.people[77] = nex_person(77, "Sam", "Dent", "2015-03-02")
        self.client.people[40] = nex_person(40, "Eve", "Dent", "1980-07-04")
        self.client.listed[77] = [listed(relation="child")]
        self.client.subscribers[501] = {"id": 40, "name": "Eve Dent", "date_of_birth": "1980-07-04"}
        question = (await self.prepare()).question
        self.assertEqual((question.policyholder, question.patient, question.relationship, question.member_id),
                         (Person("Eve", "Dent", date(1980, 7, 4)), Person("Sam", "Dent", date(2015, 3, 2)), rule.CHILD,
                          "W1234 5678"))
        self.assertIsNone(rule.missing(question))

    async def test_a_policyholder_who_is_not_named_is_the_front_desks_to_fix(self):
        self.client.listed[77] = [listed(relation="spouse")]
        self.client.subscribers[501] = None
        prepared = await self.prepare()
        self.assertEqual((prepared.question, prepared.finding.reason, prepared.finding.whose),
                         (None, rule.DETAILS_MISSING, rule.POLICYHOLDER))

    async def test_another_employers_plan_of_the_same_insurer_costs_no_search(self):
        self.client.listed[77] = [listed()]
        await self.prepare()
        searched = len(self.list.queries)
        self.client.plans[9002] = plan_row(9002, "GUARDIAN", "64246", employer_name="Weber LLC")
        self.client.people[78] = nex_person(78, "Falcon", "Dent")
        self.client.listed[78] = [listed(601, patient_id=78, plan_id=9002)]
        prepared = await self.prepare(78, now=NOW + timedelta(days=30))
        self.assertEqual((prepared.question.payer_id, len(self.list.queries), len(await self.rows())), ("64246", searched, 1))

    async def test_an_insurer_fumisync_cannot_place_is_asked_of_the_clinic_once_for_all_its_plans(self):
        self.list.answers = {"Delta": [DELTA_CA, DELTA_IL]}
        self.client.plans[9001] = plan_row(9001, "Delta", "")
        self.client.plans[9002] = plan_row(9002, "Delta", None, employer_name="Weber LLC")
        self.client.listed[77] = [listed()]
        self.client.people[78] = nex_person(78, "Falcon", "Dent")
        self.client.listed[78] = [listed(601, patient_id=78, plan_id=9002)]
        first, second = await self.prepare(), await self.prepare(78, now=NOW + timedelta(hours=1))
        self.assertEqual((first.finding.reason, second.finding.reason, first.finding.fixed_by),
                         (rule.INSURER_NOT_MATCHED, rule.INSURER_NOT_MATCHED, rule.ADMIN))
        self.assertEqual((self.list.queries, len(await self.rows())), (["Delta"], 1))
        self.assertNotIn(("patient", 77), self.client.asked)  # nobody's details are read for a question not asked

    async def test_an_id_corrected_in_the_dental_system_is_seen_at_the_next_check(self):
        # The plan is read at every check, so nothing has to be pressed or waited out.
        self.list.answers["Delta"] = [DELTA_CA, DELTA_IL]
        self.client.plans[9001] = plan_row(9001, "Delta", "")
        self.client.listed[77] = [listed()]
        self.assertEqual((await self.prepare()).finding.reason, rule.INSURER_NOT_MATCHED)
        self.client.plans[9001] = plan_row(9001, "Delta", "DDICA")
        self.list.answers["DDICA"] = [DELTA_CA]
        prepared = await self.prepare(now=NOW + timedelta(minutes=10))
        self.assertEqual((prepared.finding, prepared.question.payer_id), (None, "77777"))

    async def test_no_dental_plan_on_file_is_nothing_to_check(self):
        self.client.listed[77] = [listed(kind="medical")]
        self.assertTrue((await self.prepare()).no_insurance)
        self.assertTrue((await self.prepare(404)).no_insurance)  # a patient the system does not have
        self.assertEqual(self.list.queries, [])

    async def test_a_plan_that_names_no_insurer_cannot_be_asked_about(self):
        self.client.plans[9001] = plan_row(9001, "", "")
        self.client.listed[77] = [listed()]
        prepared = await self.prepare()
        self.assertEqual((prepared.question, prepared.finding.outcome, prepared.finding.reason),
                         (None, Outcome.NOT_CHECKED, rule.INSURER_UNKNOWN))


if __name__ == "__main__":
    unittest.main()
