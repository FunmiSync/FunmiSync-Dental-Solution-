"""Try FumiSync's eligibility checks against Stedi's sandbox (app.services.eligibility.checking),
and see which insurer FumiSync takes a dental system's carrier for (app.services.eligibility.insurers).

    .venv/bin/python -m tools.eligibility sandbox
    .venv/bin/python -m tools.eligibility sandbox --as-of 2024-06-15
    .venv/bin/python -m tools.eligibility insurer "Delta Dental of California"
    .venv/bin/python -m tools.eligibility insurer "Metlife" --id 65978

insurer: searches Stedi's list for a carrier as a clinic's dental system has it (its name, and its
electronic id when the clinic entered one) and prints what FumiSync decides: the insurer it is, or
the nearest few a person would choose from. The same search and rule a real check uses. It names
no patient, costs nothing with any key, and saves nothing.

sandbox: sends Stedi's own mock patients (its documentation's, none of them a real person) through the same
code a real check uses, and prints what FumiSync made of each answer: the outcome, the words the
clinic's team would read, and the answer as FumiSync read it (statuses, dates, reject codes). It
costs nothing with a test key.

Stedi's mock answers are frozen: their plans run through 2024. Read today, the dental ones are
"coverage ended", which is right for those dates. --as-of reads the answers as if today were that
day, so a day in 2024 shows them covered.

The key is STEDI_API_KEY from .env. With a production key these mock patients would go to real
insurers as real, paid checks. So:
- nothing is sent unless the key starts with "test_", as the test keys Stedi issues do (made in
  its portal with Test mode on; seen 2026-12-17, its documentation does not promise it);
- the first mock is sent alone. A test key always finds it; if the insurer does not, the run stops
  there and nothing more is sent.

Five of Stedi's six dental mocks are sent (the sixth asks for a list of services FumiSync never
asks for). Its error mocks exist only for a medical insurer and the general service, so those are
asked for service 30 in place of Dental Care; everything else about them is the real path.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import date

from app.config import settings
from app.domain import eligibility as rule
from app.domain import insurers as insurer_rule
from app.domain.eligibility import InsurerAnswer, Outcome, Person, Question
from app.domain.errors import IntegrationError
from app.domain.insurers import Carrier, Payer
from app.infrastructure.http_client import close_shared_client
from app.integrations.eligibility.ports import ANSWER_WITHIN
from app.integrations.eligibility.stedi import client
from app.integrations.eligibility.stedi.adapter import StediEligibility, read_answer, request_body
from app.services.eligibility import checking, insurers

TEST_NPI = "1999999984"  # Stedi's own: any NPI that passes the check digit works in test mode
TEST_KEYS_START = "test_"
GENERAL_SERVICE = "30"


@dataclass(frozen=True)
class Mock:
    insurer: str
    payer_id: str
    first_name: str
    last_name: str
    member_id: str
    birth_date: date
    expected: str            # what Stedi's documentation says this mock answers
    medical: bool = False

    @property
    def question(self) -> Question:
        return Question(payer_id=self.payer_id, npi=TEST_NPI, member_id=self.member_id,
                        policyholder=Person(self.first_name, self.last_name, self.birth_date))


# Stedi's "Eligibility mock requests" page, read 2026-12-17. The values must be exactly these.
DENTAL = (
    Mock("Ameritas", "AMTAS00425", "Falcon", "Dent", "007007007", date(1985, 6, 7), "active dental coverage"),
    Mock("Anthem Blue Cross Blue Shield of CA", "84103", "Aardvark", "Dent", "AFK987654321", date(1970, 12, 12),
         "active dental coverage"),
    Mock("Cigna", "62308", "Jaguar", "Dent", "U3141592653", date(1996, 5, 5), "active dental coverage"),
    Mock("MetLife", "10134", "Elephant", "Dent", "88877788", date(1984, 2, 29), "active dental coverage"),
    Mock("UnitedHealthcare", "52133", "Beaver", "Dent", "404404404", date(1969, 6, 28), "active dental coverage"),
)
MEDICAL = (
    Mock("UnitedHealthcare", "87726", "Jane", "Doe", "UHCINACTIVE", date(1971, 1, 1), "inactive coverage", True),
    Mock("UnitedHealthcare", "87726", "Jane", "Doe", "UHCAAA42", date(2001, 1, 1),
         "42: the insurer cannot respond now", True),
    Mock("UnitedHealthcare", "87726", "Jane", "Doe", "UHCAAA43", date(1970, 1, 1),
         "43: the clinic is not recognised", True),
    Mock("UnitedHealthcare", "87726", "John", "Doe", "UHCAAA72", date(1990, 1, 1), "72: the member ID is wrong", True),
    Mock("UnitedHealthcare", "87726", "John", "Doe", "UHCAAA73", date(1990, 1, 1), "73: the name is wrong", True),
    Mock("UnitedHealthcare", "87726", "Jane", "Doe", "UHCAAA75", date(1990, 1, 1), "75: the member is not found", True),
    Mock("UnitedHealthcare", "87726", "John", "Doe", "UHCAAA79", date(1970, 1, 1),
         "79: the insurer cannot be reached", True),
)


class Recording(StediEligibility):
    """Stedi, keeping the last answer as FumiSync read it, for printing."""

    def __init__(self):
        self.last: InsurerAnswer | None = None

    def body(self, question: Question, today: date) -> dict:
        return request_body(question, today=today)

    async def ask(self, question: Question, *, today: date, within: float = ANSWER_WITHIN) -> InsurerAnswer:
        self.last = None
        self.last = read_answer(await client.check(self.body(question, today), within=within),
                                for_dependent=question.patient is not None)
        return self.last


class MedicalMocks(Recording):
    """Stedi's error mocks are a medical insurer's, and answer only the general service."""

    def body(self, question: Question, today: date) -> dict:
        body = super().body(question, today)
        body["encounter"]["services"] = [{"system": "STC", "value": GENERAL_SERVICE}]
        return body


def _show(mock: Mock, result: checking.CheckResult, answer: InsurerAnswer | None, today: date) -> None:
    finding = result.finding
    said = rule.words(finding, insurer=mock.insurer, system="your dental system", visit_on=None, today=today)
    print(f"\n{mock.insurer} ({mock.payer_id}), mock member {mock.member_id}: Stedi documents {mock.expected}")
    print(f"  FumiSync: {finding.outcome.value} / {finding.reason}"
          + (f", fixed by {finding.fixed_by}" if finding.fixed_by else "")
          + (f" (the {finding.whose}'s detail)" if finding.fixed_by == rule.FRONT_DESK else "")
          + (", asked again by itself" if finding.retry else ""))
    print(f"  Staff read: {said.headline}. {said.detail}")
    for number, step in enumerate(said.steps, 1):
        print(f"      {number}. {step}")
    print(f"  Sent: {'yes' if result.asked else 'no'}   billed outside test mode: {'yes' if result.charged else 'no'}"
          f"   Stedi's id: {result.reference or '-'}")
    if answer is None:
        return
    for line in answer.lines:
        span = f" {line.span.start or '…'} to {line.span.end or '…'}" if line.span else ""
        print(f"      line: {line.state}, service {line.service or '-'}{', dental' if line.dental else ''}{span}")
    for span in answer.spans:
        print(f"      plan dates: {span.start or '…'} to {span.end or '…'}")
    for rejection in answer.rejections:
        print(f"      rejected: {rejection.code} at {rejection.where or '?'}, follow-up {rejection.follow_up or '-'}")
    flags = [name for name, on in (("dental benefits named", answer.dental_benefits),
                                   ("dental care listed as not covered", answer.dental_excluded),
                                   ("could not process part", answer.could_not_process)) if on]
    if flags:
        print(f"      also: {', '.join(flags)}")


async def sandbox(today: date, *, within: float) -> int:
    key = settings.stedi_api_key.strip()
    if not key:
        print("STEDI_API_KEY is empty. Put a test key in .env (Stedi's portal, Test mode on), then run again.")
        return 1
    if not key.startswith(TEST_KEYS_START):
        print("Not sent. The key in .env does not start with \"test_\", so it may be a production key, and these mock "
              "patients would go to real insurers as paid checks.\nMake a test key in Stedi's portal with Test mode on.")
        return 1
    dental, medical = Recording(), MedicalMocks()
    try:
        for number, mock in enumerate(DENTAL + MEDICAL):
            source = medical if mock.medical else dental
            result = await checking.check(mock.question, today=today, within=within, source=source)
            _show(mock, result, source.last, today)
            first_not_found = number == 0 and (source.last is None or bool(source.last.rejections))
            if first_not_found:
                print("\nStopped: a test key always finds Stedi's first mock patient. Either the key in .env is not a "
                      "test key, Stedi did not answer, or Stedi changed its mock. Nothing more was sent.")
                return 1
    finally:
        await close_shared_client()
    print(f"\n{len(DENTAL) + len(MEDICAL)} mock checks done.")
    return 0


CHECKS_IN_WORDS = {insurer_rule.CHECKS_SUPPORTED: "checks can be sent",
                   insurer_rule.CHECKS_NEED_ENROLMENT: "checks need the clinic enrolled with the insurer first",
                   insurer_rule.CHECKS_NOT_SUPPORTED: "checks cannot be sent"}
MATCHED_BY = {insurer_rule.BY_ID: "its electronic id", insurer_rule.BY_NAME: "its exact name"}


def _insurer_line(payer: Payer) -> str:
    return f"{payer.name} (id {payer.payer_id}; {CHECKS_IN_WORDS.get(payer.checks, payer.checks)})"


async def insurer(name: str, payer_id: str) -> int:
    """Which insurer FumiSync takes this carrier for. Names no patient; nothing is saved."""
    if not settings.stedi_api_key.strip():
        print("STEDI_API_KEY is empty. Put a key in .env, then run again.")
        return 1
    try:
        found = await insurers.looked_up(Carrier(name=name, payer_id=payer_id))
    except IntegrationError as error:
        print(f"The insurer search did not answer ({type(error).__name__}). Nothing was decided.")
        return 1
    finally:
        await close_shared_client()
    print(f'"{name}"' + (f", electronic id {payer_id}" if payer_id.strip() else ", no electronic id"))
    if found.state == insurer_rule.MATCHED:
        print(f"  FumiSync: matched by {MATCHED_BY[found.by]} to {_insurer_line(found.payer)}")
        if found.payer.checks != insurer_rule.CHECKS_SUPPORTED:
            print("  No paid question would be sent: its patients show \"Not checked\".")
    elif found.state == insurer_rule.TO_CHOOSE:
        print("  FumiSync: cannot tell which insurer this is. The clinic's admin chooses once, from the nearest:")
        for number, payer in enumerate(found.offered, 1):
            print(f"      {number}. {_insurer_line(payer)}")
    else:
        print("  FumiSync: the search returned no dental insurer for it.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Try eligibility checks against Stedi's sandbox, and see which "
                                                 "insurer a dental system's carrier is taken for.")
    commands = parser.add_subparsers(dest="command", required=True)
    which = commands.add_parser("insurer", help="see which insurer a dental system's carrier is taken for")
    which.add_argument("name", help="the insurer's name as the clinic's dental system has it")
    which.add_argument("--id", default="", dest="payer_id", metavar="ID",
                       help="its electronic id there, when the clinic entered one")
    run = commands.add_parser("sandbox", help="send Stedi's mock patients with a test key")
    run.add_argument("--as-of", type=date.fromisoformat, default=None, metavar="YYYY-MM-DD",
                     help="read the answers as if today were this day (Stedi's mock plans run through 2024)")
    run.add_argument("--within", type=float, default=60.0, help="seconds to wait for each answer")
    args = parser.parse_args(argv)
    if args.command == "insurer":
        return asyncio.run(insurer(args.name, args.payer_id))
    return asyncio.run(sandbox(args.as_of or date.today(), within=args.within))


if __name__ == "__main__":
    sys.exit(main())
