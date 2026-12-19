"""Stedi as FumiSync's eligibility clearinghouse (app.integrations.eligibility.stedi), and one
check from question to finding (app.services.eligibility.checking).

- The request is Stedi's documented one, field for field: Stedi refuses any field it does not know.
- Stedi's answer is read into the core's terms; one it does not document is never read as a yes
  or a no.
- Each way Stedi can fail to answer becomes the right kind of failure, and then a finding the
  clinic's team can read.
- Nothing of a request or an answer reaches the logs.

The answers come from httpx.MockTransport, shaped as Stedi documents them (its API reference and
"Active coverage and benefits", read 2026-12-17): no request leaves this machine.
"""
from datetime import date
import json
import logging
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from runtime_support import configure_test_environment
configure_test_environment()

from app.config import settings
from app.domain import eligibility as rule
from app.domain.eligibility import (
    ACTIVE, AT_DEPENDENT, AT_PAYER, AT_PROVIDER, AT_SUBSCRIBER, INACTIVE, PENDING, InsurerAnswer, Outcome, Person,
    Question, Rejection, Span,
)
from app.domain.errors import (
    CredentialsRejected, ProviderBusy, ProviderUnavailable, RequestRefused, UnexpectedAnswer,
)
from app.domain.operations import RequestNotSent
from app.infrastructure import http_client
from app.infrastructure.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from app.integrations.eligibility import registry
from app.integrations.eligibility.ports import ANSWER_WITHIN, EligibilitySource, InsurerNotCarried
from app.integrations.eligibility.stedi import client
from app.integrations.eligibility.stedi.adapter import StediEligibility, read_answer, request_body
from app.services.eligibility import checking

TODAY = date(2026, 12, 17)
VISIT = date(2026, 12, 18)
NPI = "1999999984"
FALCON = Person("Falcon", "Dent", date(1985, 6, 7))
CHILD = Person("Sam", "Dent", date(2015, 3, 2))
SECRETS = ("007007007", "Falcon", "1985-06-07", "Sam", "2015-03-02")


def question(**changes) -> Question:
    fields = {"payer_id": "AMTAS00425", "npi": NPI, "member_id": "007007007", "policyholder": FALCON}
    return Question(**{**fields, **changes})


def status(value="ACTIVE_COVERAGE", *, code="35", system="STC", **more) -> dict:
    return {"status": value, "coverageLevel": "INDIVIDUAL", "service": {"system": system, "value": code}, **more}


def answer(*statuses, subscriber=None, dependent=None, errors=None, **benefits) -> dict:
    body = {"id": "ec_550e8400-e29b-41d4-a716-446655440000", "payer": {"type": "PAYER"}, "x12": "...",
            "plans": [{"benefits": {"statuses": list(statuses), **benefits}}]}
    if subscriber is not None:
        body["subscriber"] = {"dates": subscriber}
    if dependent is not None:
        body["dependent"] = {"dates": dependent}
    if errors is not None:
        body["errors"] = errors
    return body


def error(code, *, location="SUBSCRIBER", follow_up="Please Correct and Resubmit") -> dict:
    return {"code": code, "description": "…", "followupAction": follow_up, "location": location,
            "possibleResolutions": "…"}


class RequestTests(unittest.TestCase):
    def test_it_is_stedis_own_dental_request_field_for_field(self):
        # Stedi's mock request for Ameritas, as its documentation prints it.
        self.assertEqual(request_body(question(), today=TODAY), {
            "payerId": "AMTAS00425",
            "provider": {"npi": "1999999984"},
            "subscriber": {"name": {"person": {"firstName": "Falcon", "lastName": "Dent"}},
                           "memberId": "007007007", "dateOfBirth": "1985-06-07"},
            "encounter": {"services": [{"value": "35", "system": "STC"}]},
        })

    def test_a_visit_this_month_is_named_by_its_day(self):
        body = request_body(question(visit_on=VISIT), today=TODAY)
        self.assertEqual(body["encounter"]["dates"], {"service": {"start": "2026-12-18"}})

    def test_a_visit_next_month_leaves_the_day_out(self):
        body = request_body(question(visit_on=date(2027, 1, 4)), today=date(2026, 12, 31))
        self.assertEqual(body["encounter"], {"services": [{"system": "STC", "value": "35"}]})

    def test_a_patient_on_someone_elses_plan_is_sent_as_their_dependent(self):
        body = request_body(question(patient=CHILD, relationship=rule.CHILD), today=TODAY)
        self.assertEqual(body["dependent"], {"name": {"person": {"firstName": "Sam", "lastName": "Dent"}},
                                             "dateOfBirth": "2015-03-02", "relationToSubscriber": "CHILD"})
        self.assertEqual(body["subscriber"]["memberId"], "007007007")
        self.assertNotIn("memberId", body["dependent"])

    def test_a_relationship_stedi_does_not_take_is_left_out(self):
        for relationship in (None, "", "sibling", "child"):
            with self.subTest(relationship=relationship):
                body = request_body(question(patient=CHILD, relationship=relationship), today=TODAY)
                self.assertNotIn("relationToSubscriber", body["dependent"])

    def test_our_own_reference_goes_with_it_and_nothing_else_does(self):
        body = request_body(question(reference=" chk_9f2 ", visit_on=VISIT, patient=CHILD), today=TODAY)
        self.assertEqual(body["externalPatientId"], "chk_9f2")
        self.assertEqual(set(body), {"payerId", "provider", "subscriber", "dependent", "encounter", "externalPatientId"})
        self.assertNotIn("externalPatientId", request_body(question(reference="  "), today=TODAY))

    def test_the_insurers_separators_never_go_out_and_ids_keep_their_zeros(self):
        asked = question(payer_id=" 00425 ", member_id=" 007*007:007~ ",
                         policyholder=Person(" Mary^Ann ", "O'Neil-Smith  Jr>", FALCON.birth_date))
        body = request_body(asked, today=TODAY)
        self.assertEqual(body["payerId"], "00425")
        self.assertEqual(body["subscriber"]["memberId"], "007007007")
        self.assertEqual(body["subscriber"]["name"]["person"], {"firstName": "MaryAnn", "lastName": "O'Neil-Smith Jr"})


class AnswerTests(unittest.TestCase):
    def test_stedis_own_dental_example_is_read(self):
        # "Active coverage and benefits": the plan runs all year, dental from July 1.
        read = read_answer(answer(
            status(dates={"benefit": {"start": "2024-07-01", "end": "2024-12-31"}}),
            subscriber={"plan": {"start": "2024-01-01", "end": "2024-12-31"}}))
        self.assertEqual(read.reference, "ec_550e8400-e29b-41d4-a716-446655440000")
        (line,) = read.lines
        self.assertEqual((line.state, line.service, line.dental), (ACTIVE, "35", True))
        self.assertEqual(line.span, Span(date(2024, 7, 1), date(2024, 12, 31)))
        self.assertEqual(read.spans, (Span(date(2024, 1, 1), date(2024, 12, 31)),))
        self.assertEqual((read.rejections, read.could_not_process, read.dental_excluded), ((), False, False))

    def test_every_status_stedi_documents_is_read(self):
        cases = {"ACTIVE_COVERAGE": ACTIVE, "ACTIVE_FULL_RISK_CAPITATION": ACTIVE, "ACTIVE_SERVICES_CAPITATED": ACTIVE,
                 "ACTIVE_SERVICES_CAPITATED_TO_PRIMARY_CARE_PROVIDER": ACTIVE, "ACTIVE_PENDING_INVESTIGATION": PENDING,
                 "INACTIVE": INACTIVE, "INACTIVE_PENDING_ELIGIBILITY_UPDATE": PENDING,
                 "INACTIVE_PENDING_INVESTIGATION": PENDING}
        for value, state in cases.items():
            with self.subTest(value=value):
                self.assertEqual(read_answer(answer(status(value))).lines[0].state, state)

    def test_a_status_stedi_does_not_document_is_unsure_never_a_yes_or_a_no(self):
        for value in ("SOMETHING_NEW", "", None, 7, "COVERAGE_ACTIVE"):
            with self.subTest(value=value):
                read = read_answer(answer(status(value)))
                self.assertEqual(read.lines[0].state, PENDING)
                self.assertEqual(rule.read(read, visit_on=VISIT, today=TODAY).outcome, Outcome.UNSURE)

    def test_which_lines_are_dental(self):
        read = read_answer(answer(status(code="30"), status(code="23"), status(code="41"), status(code="88"),
                                  status(code="D0120", system="CDT"), status(code="99213", system="CPT"),
                                  {"status": "ACTIVE_COVERAGE"}))
        self.assertEqual([(line.service, line.dental) for line in read.lines],
                         [("30", False), ("23", True), ("41", True), ("88", False), ("", True), ("", False), ("", False)])

    def test_a_lines_own_dates_are_the_benefits_else_the_plan_dates_on_that_line(self):
        benefit = status(dates={"benefit": {"start": "2026-07-01"}, "plan": {"start": "2026-01-01", "end": "2026-12-31"}})
        on_line = status(dates={"plan": {"start": "2026-01-01", "end": "2026-12-31"}, "eligibility": {"start": "2026-03-01"}})
        other = status(dates={"latestVisit": {"start": "2026-02-02"}})
        read = read_answer(answer(benefit, on_line, other, status()))
        self.assertEqual([line.span for line in read.lines],
                         [Span(date(2026, 7, 1), None), Span(date(2026, 3, 1), date(2026, 12, 31)), None, None])

    def test_the_patients_dates_are_the_dependents_when_the_patient_was_asked_about_as_one(self):
        body = answer(status(), subscriber={"plan": {"start": "2020-01-01"}},
                      dependent={"plan": {"start": "2026-01-01", "end": "2026-06-30"}, "eligibility": {"start": "2026-02-01"},
                                 "policy": {"end": "2026-12-31"}, "dateOfLastUpdate": {"start": "2026-12-01"}})
        self.assertEqual(read_answer(body, for_dependent=True).spans,
                         (Span(date(2026, 1, 1), date(2026, 6, 30)), Span(date(2026, 2, 1), None), Span(None, date(2026, 12, 31))))
        self.assertEqual(read_answer(body).spans, (Span(date(2020, 1, 1), None),))

    def test_a_dependent_sent_back_as_the_subscriber_is_read_from_there(self):
        body = answer(status(), subscriber={"eligibility": {"start": "2026-01-01"}})
        self.assertEqual(read_answer(body, for_dependent=True).spans, (Span(date(2026, 1, 1), None),))

    def test_dates_that_cannot_be_read_are_left_out(self):
        body = answer(status(dates={"benefit": {"start": "soon"}}),
                      subscriber={"plan": {"start": "20260101", "end": "2026-12-31T00:00:00Z"}, "eligibility": "2026",
                                  "policy": {"start": None}})
        read = read_answer(body)
        self.assertIsNone(read.lines[0].span)
        self.assertEqual(read.spans, (Span(date(2026, 1, 1), date(2026, 12, 31)),))

    def test_what_the_plan_pays_for_dental_work_counts_as_dental_benefits(self):
        dental = {"service": {"system": "STC", "value": "35"}, "amount": "50"}
        medical = {"service": {"system": "STC", "value": "30"}, "amount": "50"}
        for kind in ("coInsurance", "coPayment", "deductible", "outOfPocket", "limitations", "unlimited"):
            with self.subTest(kind=kind):
                self.assertTrue(read_answer(answer(**{kind: [medical, dental]})).dental_benefits)
                self.assertFalse(read_answer(answer(**{kind: [medical]})).dental_benefits)

    def test_what_the_plan_does_not_pay_for_is_no_dental_benefit(self):
        dental = {"service": {"system": "STC", "value": "35"}}
        for kind in ("nonCovered", "exclusions", "benefitDisclaimer", "otherOrAdditionalPayer",
                     "contactFollowingEntityForInformation", "cannotProcess"):
            with self.subTest(kind=kind):
                self.assertFalse(read_answer(answer(**{kind: [dental]})).dental_benefits)
        # invalidEntries is an object of lists, not a list.
        self.assertFalse(read_answer(answer(invalidEntries={"coPayment": [dental]})).dental_benefits)

    def test_dental_care_listed_as_not_covered_is_kept_and_one_dental_service_is_not(self):
        general = status(code="30")
        excluded = read_answer(answer(general, nonCovered=[{"service": {"system": "STC", "value": "35"}}]))
        self.assertTrue(excluded.dental_excluded)
        self.assertEqual(rule.read(excluded, visit_on=VISIT, today=TODAY).reason, rule.DENTAL_NOT_COVERED)
        braces = read_answer(answer(general, nonCovered=[{"service": {"system": "STC", "value": "38"}},
                                                         {"service": {"system": "CDT", "value": "D8080"}}]))
        self.assertFalse(braces.dental_excluded)
        self.assertEqual(rule.read(braces, visit_on=VISIT, today=TODAY).outcome, Outcome.COVERED)

    def test_cannot_process_is_kept(self):
        self.assertTrue(read_answer(answer(cannotProcess=[{"messages": ["CALL US"]}])).could_not_process)
        self.assertFalse(read_answer(answer(status(), cannotProcess=[])).could_not_process)

    def test_the_insurers_rejections_are_read_with_where_and_what_next(self):
        body = answer(errors=[error("75"), error("43", location="PROVIDER", follow_up="Resubmission Not Allowed"),
                              error("42", location="PAYER", follow_up="Resubmission Allowed"),
                              error(" ao ", location="DEPENDENT_BENEFITS", follow_up="Something new"),
                              error("79", location="2100A", follow_up=None)])
        self.assertEqual(read_answer(body).rejections, (
            Rejection("75", AT_SUBSCRIBER, "C"), Rejection("43", AT_PROVIDER, "N"), Rejection("42", AT_PAYER, "R"),
            Rejection("AO", AT_DEPENDENT, ""), Rejection("79", "", "")))

    def test_every_follow_up_and_level_stedi_documents_is_read(self):
        labels = {"Please Correct and Resubmit": "C", "Resubmission Not Allowed": "N",
                  "Please Resubmit Original Transaction": "P", "Resubmission Allowed": "R",
                  "Do Not Resubmit; Inquiry Initiated to a Third Party": "S", "Please Wait 30 Days and Resubmit": "W",
                  "Please Wait 10 Days and Resubmit": "X",
                  "Do Not Resubmit; We Will Hold Your Request and Respond Again Shortly": "Y"}
        for label, letter in labels.items():
            with self.subTest(label=label):
                self.assertEqual(read_answer(answer(errors=[error("42", follow_up=label)])).rejections[0].follow_up, letter)
        levels = {"ENVELOPE": AT_PAYER, "PAYER": AT_PAYER, "PROVIDER": AT_PROVIDER, "SUBSCRIBER": AT_SUBSCRIBER,
                  "SUBSCRIBER_BENEFITS": AT_SUBSCRIBER, "DEPENDENT": AT_DEPENDENT, "DEPENDENT_BENEFITS": AT_DEPENDENT}
        for location, where in levels.items():
            with self.subTest(location=location):
                self.assertEqual(read_answer(answer(errors=[error("75", location=location)])).rejections[0].where, where)

    def test_an_answer_stedi_does_not_document_is_never_read_as_an_empty_one(self):
        shapes = {"null": None, "a list": [], "text": "OK", "no id": {"plans": []}, "id not text": {"id": 7},
                  "plans not a list": {"id": "ec_1", "plans": {"benefits": {}}},
                  "errors not a list": {"id": "ec_1", "errors": {"code": "75"}},
                  "statuses not a list": {"id": "ec_1", "plans": [{"benefits": {"statuses": {"status": "INACTIVE"}}}]}}
        for name, body in shapes.items():
            with self.subTest(name), self.assertRaises(UnexpectedAnswer):
                read_answer(body)

    def test_an_answer_with_only_its_id_says_nothing(self):
        read = read_answer({"id": "ec_1"})
        self.assertEqual(read, InsurerAnswer(reference="ec_1"))
        self.assertEqual(rule.read(read, visit_on=VISIT, today=TODAY).reason, rule.NOT_SAID)

    def test_what_stedi_bills_for(self):
        source = StediEligibility()
        self.assertTrue(source.charged(read_answer(answer(status()))))
        self.assertTrue(source.charged(read_answer(answer(errors=[error("75")]))))  # a rejection is an answer
        for code in ("42", "80", "79"):
            with self.subTest(code=code):
                self.assertFalse(source.charged(read_answer(answer(errors=[error("75"), error(code)]))))

    def test_the_registry_hands_out_stedi_as_the_core_knows_it(self):
        self.assertIsInstance(registry.eligibility_source(), EligibilitySource)
        self.assertEqual(registry.eligibility_source().name, "stedi")


class Served(unittest.IsolatedAsyncioTestCase):
    """Stedi answered by `self.reply(request)` instead of a server, with a key set and a fresh breaker."""

    def setUp(self):
        self.requests: list[httpx.Request] = []
        self.reply = lambda request: httpx.Response(200, json=answer(status()))

        def serve(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.reply(request)

        new_client = http_client._new_client  # a tool closes its client as it ends: each run makes its own
        for patcher in (patch.object(http_client, "_new_client",
                                     side_effect=lambda: new_client(transport=httpx.MockTransport(serve))),
                        patch.object(settings, "stedi_api_key", "test_key_123"),
                        patch.object(settings, "stedi_base_url", "https://healthcare.us.stedi.com/2026-06-01/"),
                        patch.object(client, "_BREAKER", CircuitBreaker(max_failures=5, reset_timeout=30,
                                                                        half_open_max_calls=1, name="stedi-test"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await http_client.close_shared_client()

    def replies(self, status_code, body=None, **headers):
        self.reply = lambda request: httpx.Response(status_code, json=body, headers=headers)


class ClientTests(Served):
    async def ask(self, **changes) -> InsurerAnswer:
        return await StediEligibility().ask(question(**changes), today=TODAY)

    async def test_one_question_is_one_post_with_fumisyncs_key(self):
        read = await self.ask(visit_on=VISIT, reference="chk_1")
        (request,) = self.requests
        self.assertEqual((request.method, str(request.url)),
                         ("POST", "https://healthcare.us.stedi.com/2026-06-01/eligibility-check"))
        self.assertEqual(request.headers["authorization"], "test_key_123")
        self.assertEqual(request.headers["content-type"], "application/json")
        self.assertEqual(json.loads(request.content), request_body(question(visit_on=VISIT, reference="chk_1"), today=TODAY))
        self.assertEqual((read.reference[:3], read.lines[0].state), ("ec_", ACTIVE))

    async def test_it_waits_longer_than_stedi_keeps_a_question_open(self):
        await self.ask()
        self.assertGreater(ANSWER_WITHIN, 120)
        self.assertEqual(self.requests[0].extensions["timeout"]["read"], ANSWER_WITHIN)
        await StediEligibility().ask(question(), today=TODAY, within=20)
        self.assertEqual(self.requests[1].extensions["timeout"]["read"], 20)

    async def test_without_a_key_nothing_is_sent(self):
        for key in ("", "   "):
            with self.subTest(key=key), patch.object(settings, "stedi_api_key", key):
                with self.assertRaises(CredentialsRejected):
                    await self.ask()
        self.assertEqual(self.requests, [])

    async def test_a_refused_key_is_fumisyncs_own(self):
        for status_code in (401, 403):
            with self.subTest(status_code=status_code):
                self.replies(status_code, {"message": "Unauthorized"})
                with self.assertRaises(CredentialsRejected):
                    await self.ask()

    async def test_too_many_open_checks_is_no_outage_and_nothing_was_asked(self):
        self.replies(429, {"message": "Unable to Respond at Current Time"})
        for _ in range(8):  # more than the breaker's limit: it must stay closed
            with self.assertRaises(ProviderBusy) as raised:
                await self.ask()
            self.assertIsInstance(raised.exception, RequestNotSent)
        self.assertEqual(len(self.requests), 8)

    async def test_an_outage_is_unavailable_and_the_question_is_not_sent_twice(self):
        for status_code in (500, 503, 504, 408):
            with self.subTest(status_code=status_code):
                self.requests.clear()
                self.replies(status_code, {"message": "…"})
                with self.assertRaises(ProviderUnavailable) as raised:
                    await self.ask()
                self.assertNotIsInstance(raised.exception, RequestNotSent)  # it may have reached the insurer
                self.assertEqual(len(self.requests), 1)

    async def test_no_answer_in_time_is_unavailable(self):
        def too_slow(request):
            raise httpx.ReadTimeout("no answer", request=request)
        self.reply = too_slow
        with self.assertRaises(ProviderUnavailable) as raised:
            await self.ask()
        self.assertNotIsInstance(raised.exception, RequestNotSent)
        self.assertEqual(len(self.requests), 1)

    async def test_no_connection_means_nothing_was_sent(self):
        def unreachable(request):
            raise httpx.ConnectError("no route", request=request)
        self.reply = unreachable
        with self.assertRaises(ProviderUnavailable) as raised:
            await self.ask()
        self.assertIsInstance(raised.exception, RequestNotSent)

    async def test_after_repeated_outages_the_next_question_is_not_sent(self):
        self.replies(503, {})
        for _ in range(5):
            with self.assertRaises(ProviderUnavailable):
                await self.ask()
        with self.assertRaises(CircuitBreakerOpenError):
            await self.ask()
        self.assertEqual(len(self.requests), 5)

    async def test_a_question_stedi_refuses_is_refused_not_unavailable(self):
        for status_code, body in ((400, {"message": "Unknown field: subscriber.ssn"}), (404, {}), (413, {}), (451, {}),
                                  (400, None), (400, ["x"]), (400, {"errors": "x", "message": None})):
            with self.subTest(status_code=status_code, body=body):
                self.replies(status_code, body)
                with self.assertRaises(RequestRefused) as raised:
                    await self.ask()
                self.assertNotIsInstance(raised.exception, InsurerNotCarried)
                self.assertNotIsInstance(raised.exception, ProviderUnavailable)

    async def test_an_insurer_stedi_does_not_carry_is_told_apart(self):
        bodies = (
            {"message": "Payer AHS is not configured. Please check our published payer list or contact Stedi support to resolve."},
            {"message": "Payer 123 (Stedi Payer ID ABC) is not configured for eligibility checks. Please check our "
                        "published payer list or contact Stedi support to resolve."},
            {"message": "One of the participants in the request could not be identified.", "errors": [error("79", location="PAYER")]},
            {"errors": [error("t4", location="PAYER")]},
        )
        for body in bodies:
            with self.subTest(body=body):
                self.replies(400, body)
                with self.assertRaises(InsurerNotCarried) as raised:
                    await self.ask()
                self.assertIsInstance(raised.exception, RequestRefused)

    async def test_an_answer_that_is_not_json_is_unexpected_never_a_crash(self):
        for content in (b"<html>Bad gateway</html>", b"", b'{"id": "ec_1", "plans": ['):
            with self.subTest(content=content):
                self.reply = lambda request: httpx.Response(200, content=content)
                with self.assertRaises(UnexpectedAnswer):
                    await self.ask()
                result = await checking.check(question(), today=TODAY)
                self.assertEqual((result.finding.outcome, result.finding.reason, result.asked, result.charged),
                                 (Outcome.NOT_CHECKED, rule.REQUEST_PROBLEM, True, False))

    async def test_an_insurers_rejection_comes_back_as_an_answer_not_a_failure(self):
        self.replies(200, answer(errors=[error("75")]))
        self.assertEqual((await self.ask()).rejections, (Rejection("75", AT_SUBSCRIBER, "C"),))

    async def test_nothing_of_a_request_or_an_answer_is_logged(self):
        echo = {"message": "Invalid subscriber Falcon Dent 007007007 born 1985-06-07"}
        replies = ((200, answer(status())), (400, echo), (401, echo), (429, echo), (503, echo),
                   (400, {"message": "Payer AMTAS00425 is not configured.", "errors": [error("79")]}))
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("test").debug("so that the capture is never empty")
            for status_code, body in replies:
                self.replies(status_code, body)
                try:
                    await checking.check(question(patient=CHILD, relationship=rule.CHILD, visit_on=VISIT), today=TODAY)
                except Exception as failed:  # the service turns every failure into a finding
                    self.fail(f"{status_code} raised {failed!r}")
        self.assertEqual(len(self.requests), len(replies))
        for record in logs.records:
            written = json.dumps({name: repr(value) for name, value in vars(record).items()}) + record.getMessage()
            for secret in SECRETS:
                self.assertNotIn(secret, written)
        refusals = [record for record in logs.records if getattr(record, "reject_codes", None) is not None]
        self.assertEqual([(record.http_status, record.reject_codes) for record in refusals], [(400, []), (400, ["79"])])


class CheckTests(Served):
    async def check(self, **changes) -> checking.CheckResult:
        return await checking.check(question(visit_on=VISIT, reference="chk_1", **changes), today=TODAY)

    async def test_an_active_answer_is_covered_charged_and_keeps_stedis_reference(self):
        self.replies(200, answer(status(), subscriber={"plan": {"start": "2026-01-01", "end": "2026-12-31"}}))
        result = await self.check()
        self.assertEqual((result.finding.outcome, result.finding.ends), (Outcome.COVERED, date(2026, 12, 31)))
        self.assertEqual((result.asked, result.answered, result.charged, result.reference),
                         (True, True, True, "ec_550e8400-e29b-41d4-a716-446655440000"))

    async def test_a_question_sure_to_be_rejected_is_not_sent(self):
        cases = {"no insurer id": ({"payer_id": ""}, Outcome.NOT_CHECKED, rule.INSURER_UNKNOWN),
                 "no npi": ({"npi": ""}, Outcome.TO_FIX, rule.NPI_MISSING),
                 "no member id": ({"member_id": ""}, Outcome.TO_FIX, rule.DETAILS_MISSING),
                 "no birth date": ({"policyholder": Person("Falcon", "Dent")}, Outcome.TO_FIX, rule.BIRTH_DATE_MISSING)}
        for name, (changes, outcome, reason) in cases.items():
            with self.subTest(name):
                result = await self.check(**changes)
                self.assertEqual((result.finding.outcome, result.finding.reason), (outcome, reason))
                self.assertEqual((result.asked, result.answered, result.charged, result.reference), (False, False, False, ""))
        self.assertEqual(self.requests, [])

    async def test_an_insurers_rejection_is_a_finding_and_is_paid_for(self):
        self.replies(200, answer(errors=[error("72")]))
        result = await self.check()
        self.assertEqual((result.finding.outcome, result.finding.reason, result.finding.fixed_by),
                         (Outcome.TO_FIX, rule.MEMBER_ID, rule.FRONT_DESK))
        self.assertEqual((result.asked, result.charged), (True, True))

    async def test_a_rejection_about_the_policyholder_reaches_the_finding(self):
        self.replies(200, answer(errors=[error("71", location="SUBSCRIBER")]))
        result = await self.check(patient=CHILD, relationship=rule.CHILD)
        self.assertEqual((result.finding.reason, result.finding.whose), (rule.BIRTH_DATE, rule.POLICYHOLDER))
        self.assertIn("dependent", json.loads(self.requests[0].content))

    async def test_the_dependents_own_dates_decide_for_a_dependent(self):
        self.replies(200, answer(status(), subscriber={"plan": {"start": "2020-01-01"}},
                                 dependent={"plan": {"start": "2026-01-01", "end": "2026-11-30"}}))
        result = await self.check(patient=CHILD, relationship=rule.CHILD)
        self.assertEqual((result.finding.reason, result.finding.ends), (rule.COVERAGE_ENDS, date(2026, 11, 30)))
        self.assertEqual((await self.check()).finding.outcome, Outcome.COVERED)

    async def test_the_insurer_not_answering_is_asked_again_and_is_free(self):
        self.replies(200, answer(errors=[error("42", location="PAYER", follow_up="Resubmission Allowed")]))
        result = await self.check()
        self.assertEqual((result.finding.outcome, result.finding.reason, result.finding.retry),
                         (Outcome.NO_ANSWER, rule.INSURER_NOT_ANSWERING, True))
        # An answer came and was read; what it says is that the insurer is not answering now.
        self.assertEqual((result.asked, result.answered, result.charged), (True, True, False))

    async def test_each_way_of_getting_no_answer_is_a_finding_in_whose_problem_it_is(self):
        not_configured = {"message": "Payer X is not configured. Please check our published payer list."}
        cases = {
            "too many open checks": (429, {}, Outcome.NO_ANSWER, rule.CHECK_DELAYED, True, False),
            "outage": (503, {}, Outcome.NO_ANSWER, rule.CHECK_DELAYED, True, True),
            "key refused": (401, {}, Outcome.NOT_CHECKED, rule.NOT_CONNECTED, False, False),
            "insurer not carried": (400, not_configured, Outcome.NOT_CHECKED, rule.INSURER_UNREACHABLE, False, False),
            "question refused": (400, {"message": "bad field"}, Outcome.NOT_CHECKED, rule.REQUEST_PROBLEM, False, False),
            "answer not readable": (200, {"plans": []}, Outcome.NOT_CHECKED, rule.REQUEST_PROBLEM, False, True),
        }
        for name, (status_code, body, outcome, reason, retry, asked) in cases.items():
            with self.subTest(name):
                self.replies(status_code, body)
                result = await self.check()
                self.assertEqual((result.finding.outcome, result.finding.reason, result.finding.retry),
                                 (outcome, reason, retry))
                self.assertEqual((result.asked, result.answered, result.charged, result.reference), (asked, False, False, ""))
                self.assertIsNone(result.finding.fixed_by)

    async def test_no_key_is_fumisyncs_to_fix_and_nothing_is_sent(self):
        with patch.object(settings, "stedi_api_key", ""):
            result = await self.check()
        self.assertEqual((result.finding.outcome, result.finding.reason), (Outcome.NOT_CHECKED, rule.NOT_CONNECTED))
        self.assertEqual(self.requests, [])

    async def test_an_open_breaker_or_no_connection_waits_and_tries_again(self):
        source = MagicMock(spec=StediEligibility)
        for failure in (CircuitBreakerOpenError("open"), client.StediNotReachedError("no route")):
            with self.subTest(failure=type(failure).__name__):
                source.ask = AsyncMock(side_effect=failure)
                with patch.object(checking, "eligibility_source", return_value=source):
                    result = await self.check()
                self.assertEqual((result.finding.outcome, result.finding.reason, result.finding.retry, result.asked),
                                 (Outcome.NO_ANSWER, rule.CHECK_DELAYED, True, False))

    async def test_the_core_asks_through_the_port_with_the_clinics_date(self):
        source = MagicMock(spec=StediEligibility)
        source.ask = AsyncMock(return_value=InsurerAnswer(reference="ec_9"))
        source.charged = MagicMock(return_value=True)
        with patch.object(checking, "eligibility_source", return_value=source):
            result = await checking.check(question(visit_on=VISIT), today=TODAY, within=30)
        self.assertEqual(source.ask.await_args.kwargs, {"today": TODAY, "within": 30})
        self.assertEqual((result.finding.reason, result.reference, result.charged), (rule.NOT_SAID, "ec_9", True))


class SandboxToolTests(Served):
    """tools.eligibility sandbox: Stedi's mock patients through the real path, never with a key
    that is not a test key (with a production key they would be real, paid checks)."""

    def run_tool(self, *argv):
        from tools import eligibility as tool
        with patch("builtins.print") as printed:
            code = tool.main(list(argv))
        return code, "\n".join(" ".join(str(part) for part in call.args) for call in printed.call_args_list)

    async def in_thread(self, *argv):
        # main() runs its own event loop, as from a shell.
        import asyncio
        return await asyncio.to_thread(self.run_tool, *argv)

    def test_the_mocks_are_stedis_documented_requests(self):
        from tools import eligibility as tool
        self.assertEqual(request_body(tool.DENTAL[0].question, today=TODAY), {
            "payerId": "AMTAS00425", "provider": {"npi": "1999999984"},
            "subscriber": {"name": {"person": {"firstName": "Falcon", "lastName": "Dent"}},
                           "memberId": "007007007", "dateOfBirth": "1985-06-07"},
            "encounter": {"services": [{"system": "STC", "value": "35"}]}})
        self.assertEqual(tool.MedicalMocks().body(tool.MEDICAL[1].question, TODAY), {
            "payerId": "87726", "provider": {"npi": "1999999984"},
            "subscriber": {"name": {"person": {"firstName": "Jane", "lastName": "Doe"}},
                           "memberId": "UHCAAA42", "dateOfBirth": "2001-01-01"},
            "encounter": {"services": [{"system": "STC", "value": "30"}]}})
        for mock in tool.DENTAL + tool.MEDICAL:
            with self.subTest(mock=mock.member_id):
                self.assertIsNone(rule.missing(mock.question))

    async def test_nothing_is_sent_with_a_key_that_is_not_a_test_key(self):
        # Stedi's documentation's own example key, and near misses.
        for key in ("Jclcke.ZHqS3demo4dS16XZ1KeyBY7", "TEST_abc.def", "prod_test_abc.def", "Key test_abc.def"):
            with self.subTest(key=key), patch.object(settings, "stedi_api_key", key):
                code, said = await self.in_thread("sandbox")
                self.assertEqual((code, self.requests), (1, []))
                self.assertIn("may be a production key", said)
                self.assertNotIn(key, said)

    async def test_nothing_is_sent_without_a_key(self):
        with patch.object(settings, "stedi_api_key", ""):
            code, said = await self.in_thread("sandbox")
        self.assertEqual((code, self.requests), (1, []))
        self.assertIn("STEDI_API_KEY is empty", said)

    async def test_frozen_mock_dates_are_read_on_the_day_asked_for(self):
        # Stedi's dental mocks, as they really answer: plans that ran through 2024.
        self.replies(200, answer(status(), subscriber={"plan": {"start": "2024-01-01", "end": "2024-12-31"}}))
        code, said = await self.in_thread("sandbox")
        self.assertEqual(code, 0)
        self.assertEqual((said.count("not_covered / coverage_ends"), said.count("covered / covered")), (12, 0))
        self.requests.clear()
        code, said = await self.in_thread("sandbox", "--as-of", "2024-06-15")
        self.assertEqual((code, said.count("covered / covered"), said.count("coverage_ends")), (0, 12, 0))
        # The day read on is ours alone: the mock requests must stay exactly Stedi's.
        self.assertTrue(all("dates" not in json.loads(request.content)["encounter"] for request in self.requests))

    async def test_it_stops_at_the_first_mock_an_insurer_does_not_find(self):
        # What a production key would get: the mock person is nobody's member.
        for status_code, body in ((200, answer(errors=[error("75")])), (401, {}), (503, {})):
            with self.subTest(status_code=status_code):
                self.requests.clear()
                self.replies(status_code, body)
                code, said = await self.in_thread("sandbox")
                self.assertEqual((code, len(self.requests)), (1, 1))
                self.assertIn("Nothing more was sent", said)

    async def test_with_a_test_key_every_mock_is_sent_once_and_read(self):
        def mocked(request):
            sent = json.loads(request.content)
            member = sent["subscriber"]["memberId"]
            if member.startswith("UHCAAA"):
                follow_up = "Resubmission Allowed" if member == "UHCAAA42" else "Please Correct and Resubmit"
                return httpx.Response(200, json=answer(errors=[error(member[-2:], follow_up=follow_up)]))
            return httpx.Response(200, json=answer(status("INACTIVE" if member == "UHCINACTIVE" else "ACTIVE_COVERAGE",
                                                          code=sent["encounter"]["services"][0]["value"])))
        self.reply = mocked
        code, said = await self.in_thread("sandbox")
        self.assertEqual((code, len(self.requests)), (0, 12))
        services = [json.loads(request.content)["encounter"]["services"] for request in self.requests]
        self.assertEqual(services, [[{"system": "STC", "value": "35"}]] * 5 + [[{"system": "STC", "value": "30"}]] * 7)
        for expected in ("covered / covered", "not_covered / inactive", "no_answer / insurer_not_answering",
                         "to_fix / clinic_not_recognised", "to_fix / member_id", "to_fix / name",
                         "to_fix / member_not_found", "not_checked / insurer_unreachable", "12 mock checks done"):
            self.assertIn(expected, said)
        self.assertNotIn("test_key_123", said)


if __name__ == "__main__":
    unittest.main()
