"""Stedi as FumiSync's eligibility clearinghouse: a Question into Stedi's request, and Stedi's
answer into an InsurerAnswer (app.integrations.eligibility.ports).

The request (Stedi's redesigned JSON endpoint, which refuses any field it does not know):
- payerId, provider.npi, and the policyholder as `subscriber` (member ID, name, date of birth).
  No provider name: Stedi takes it from the NPI's public record, as it recommends.
- `dependent` only for a patient on the policyholder's plan with no member ID of their own.
- One service: "Dental Care" (STC 35). Without it Stedi asks for general medical cover, and many
  dental insurers then answer with nothing useful; with several, insurers differ in which they
  answer.
- The visit's day only when insurers answer for it (domain.eligibility.date_to_ask_about).
- externalPatientId: FumiSync's own opaque reference, never a name.

The answer (the `plans` shape):
- errors[]: the insurers' rejections, with Stedi's label for the follow-up turned back into the
  insurers' letter.
- plans[].benefits.statuses[]: one coverage line each. A status FumiSync does not know is read as
  pending (unsure), never as active or inactive.
- The patient's dates: the dependent's own when the patient was asked about as one and the insurer
  sent them back, else the subscriber's; of those, plan, eligibility and policy.
- A coverage line's dates: the benefit's own, else the plan and eligibility dates the insurer
  put on that line.
- Whether the plan names something it pays for dental work (a co-payment, a deductible, a limit),
  whether it lists Dental Care itself as not covered, and whether the insurer said it could not
  process part of the question.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app.domain import eligibility, insurers
from app.domain.eligibility import CoverageLine, InsurerAnswer, Person, Question, Rejection, Span
from app.domain.errors import UnexpectedAnswer
from app.domain.insurers import Payer
from app.integrations.eligibility.ports import ANSWER_WITHIN
from app.integrations.eligibility.stedi import client

# X12's own separators: an insurer reads a field holding one as two fields.
NEVER_SENT = str.maketrans("", "", "~*:^>")
# Stedi's label for each follow-up the insurers send as a letter.
FOLLOW_UPS = {
    "please correct and resubmit": "C",
    "resubmission not allowed": "N",
    "please resubmit original transaction": "P",
    "resubmission allowed": "R",
    "do not resubmit; inquiry initiated to a third party": "S",
    "please wait 30 days and resubmit": "W",
    "please wait 10 days and resubmit": "X",
    "do not resubmit; we will hold your request and respond again shortly": "Y",
}
LEVELS = {
    "ENVELOPE": eligibility.AT_PAYER, "PAYER": eligibility.AT_PAYER, "PROVIDER": eligibility.AT_PROVIDER,
    "SUBSCRIBER": eligibility.AT_SUBSCRIBER, "SUBSCRIBER_BENEFITS": eligibility.AT_SUBSCRIBER,
    "DEPENDENT": eligibility.AT_DEPENDENT, "DEPENDENT_BENEFITS": eligibility.AT_DEPENDENT,
}
# Not billed (Stedi's billing page, read 2026-12-15): the insurer did not answer (42, 80), or
# could not be reached (79). Every other answer an insurer gave is, a rejection included.
NOT_BILLED = frozenset({"42", "80", "79"})
# The lists in plans[].benefits that say what the plan pays for a service. The others say what it
# does not (nonCovered, exclusions), or carry notes, contacts and other insurers.
PAID_FOR = ("coInsurance", "coPayment", "deductible", "outOfPocket", "limitations", "unlimited", "costContainment")


class StediEligibility:
    name = "stedi"

    async def ask(self, question: Question, *, today: date, within: float = ANSWER_WITHIN) -> InsurerAnswer:
        answer = await client.check(request_body(question, today=today), within=within)
        return read_answer(answer, for_dependent=question.patient is not None)

    def charged(self, answer: InsurerAnswer) -> bool:
        return not any(rejection.code in NOT_BILLED for rejection in answer.rejections)

    async def find_payers(self, query: str, *, waiting: bool = False) -> list[Payer]:
        query = " ".join(query.split())
        if not query:
            return []
        return read_payers(await client.search_payers(query, waiting=waiting))


# ------------------------------------------------------------------ its list of insurers

# transactionSupport.eligibilityCheck, in the core's words. A value Stedi does not document is
# read as not supported: no paid question goes to an insurer Stedi may not reach.
CHECKS = {"SUPPORTED": insurers.CHECKS_SUPPORTED, "ENROLLMENT_REQUIRED": insurers.CHECKS_NEED_ENROLMENT,
          "NOT_SUPPORTED": insurers.CHECKS_NOT_SUPPORTED}


def read_payers(answer: Any) -> list[Payer]:
    """Stedi's search results, nearest first as it sent them. A question names an insurer by its
    primaryPayerId ("you can use it as the payerId in subsequent eligibility check requests");
    stediId is the reference that never changes, should the primary id."""
    if not isinstance(answer, dict) or not isinstance(answer.get("items"), list):
        raise UnexpectedAnswer("The eligibility service's insurer search has no list of items")
    payers = []
    for item in answer["items"]:
        payer = item.get("payer") if isinstance(item, dict) else None
        if not isinstance(payer, dict):
            raise UnexpectedAnswer("The eligibility service's insurer search holds something other than insurers")
        ref, payer_id, name = (_word(payer.get(field)) for field in ("stediId", "primaryPayerId", "displayName"))
        if not ref or not payer_id or not name:
            raise UnexpectedAnswer("The eligibility service's insurer search sent an insurer without its id or name")
        support = payer.get("transactionSupport")
        checks = CHECKS.get(_word(support.get("eligibilityCheck") if isinstance(support, dict) else None).upper(),
                            insurers.CHECKS_NOT_SUPPORTED)
        payers.append(Payer(ref=ref, payer_id=payer_id, name=name, ids=frozenset(_words(payer.get("aliases"))),
                            names=frozenset(_words(payer.get("names"))),
                            dental="dental" in {word.lower() for word in _words(payer.get("coverageTypes"))},
                            checks=checks))
    return payers


def _word(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _words(value: Any) -> list[str]:
    return [word for word in (_word(item) for item in value) if word] if isinstance(value, list) else []


# ------------------------------------------------------------------ the request

def request_body(question: Question, *, today: date) -> dict[str, Any]:
    body: dict[str, Any] = {
        "payerId": question.payer_id.strip(),
        "provider": {"npi": question.npi.strip()},
        "subscriber": {**_person(question.policyholder), "memberId": _clean(question.member_id)},
        "encounter": {"services": [{"system": "STC", "value": eligibility.DENTAL_CARE}]},
    }
    if question.patient is not None:
        body["dependent"] = _person(question.patient)
        if question.relationship in eligibility.RELATIONSHIPS:
            body["dependent"]["relationToSubscriber"] = question.relationship
    asked = eligibility.date_to_ask_about(question.visit_on, today)
    if asked is not None:
        body["encounter"]["dates"] = {"service": {"start": asked.isoformat()}}
    if question.reference.strip():
        body["externalPatientId"] = question.reference.strip()
    return body


def _person(person: Person) -> dict[str, Any]:
    sent: dict[str, Any] = {"name": {"person": {"firstName": _clean(person.first_name),
                                                "lastName": _clean(person.last_name)}}}
    if person.birth_date is not None:
        sent["dateOfBirth"] = person.birth_date.isoformat()
    return sent


def _clean(value: str) -> str:
    return " ".join(value.translate(NEVER_SENT).split())


# ------------------------------------------------------------------ the answer

def read_answer(answer: Any, *, for_dependent: bool = False) -> InsurerAnswer:
    if not isinstance(answer, dict) or not isinstance(answer.get("id"), str):
        raise UnexpectedAnswer("The eligibility service's answer has no id")
    rejections = tuple(_rejection(error) for error in _list(answer, "errors") if isinstance(error, dict))
    lines: list[CoverageLine] = []
    dental_benefits = dental_excluded = could_not_process = False
    for plan in _list(answer, "plans"):
        benefits = plan.get("benefits") if isinstance(plan, dict) else None
        if not isinstance(benefits, dict):
            continue
        for status in _list(benefits, "statuses"):
            if isinstance(status, dict):
                lines.append(_line(status))
        could_not_process = could_not_process or bool(_list(benefits, "cannotProcess"))
        for kind in PAID_FOR:
            dental_benefits = dental_benefits or any(_service(entry)[1] for entry in _entries(benefits, kind))
        dental_excluded = dental_excluded or any(
            _service(entry)[0] == eligibility.DENTAL_CARE for entry in _entries(benefits, "nonCovered"))
    return InsurerAnswer(reference=answer["id"], rejections=rejections, lines=tuple(lines),
                         spans=_person_spans(answer, for_dependent=for_dependent),
                         dental_benefits=dental_benefits, dental_excluded=dental_excluded,
                         could_not_process=could_not_process)


def _list(holder: dict, name: str) -> list:
    value = holder.get(name)
    if value is None:
        return []
    if not isinstance(value, list):
        raise UnexpectedAnswer(f"The eligibility service's answer has no list of {name}")
    return value


def _entries(benefits: dict, kind: str) -> list[dict]:
    entries = benefits.get(kind)
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _rejection(error: dict) -> Rejection:
    follow_up = FOLLOW_UPS.get(str(error.get("followupAction") or "").strip().lower(), "")
    return Rejection(code=str(error.get("code") or "").strip().upper(),
                     where=LEVELS.get(str(error.get("location") or "").strip().upper(), ""), follow_up=follow_up)


def _line(status: dict) -> CoverageLine:
    code, dental = _service(status)
    return CoverageLine(state=_state(status.get("status")), service=code, dental=dental,
                        span=_own_span(status.get("dates")))


def _state(status: Any) -> str:
    text = str(status or "").strip().upper()
    if "PENDING" in text:
        return eligibility.PENDING
    if text.startswith("INACTIVE"):
        return eligibility.INACTIVE
    if text.startswith("ACTIVE"):
        return eligibility.ACTIVE
    return eligibility.PENDING  # a value Stedi does not document: unsure, never a yes or a no


def _service(entry: dict) -> tuple[str, bool]:
    """The service a line or benefit is for, and whether it is dental: one of the insurers'
    dental service types, or any dental procedure code (CDT)."""
    service = entry.get("service")
    if not isinstance(service, dict):
        return "", False
    system, value = str(service.get("system") or "").strip().upper(), str(service.get("value") or "").strip().upper()
    if system == "CDT":
        return "", True
    if system == "STC":
        return value, value in eligibility.DENTAL_SERVICES
    return "", False


def _own_span(dates: Any) -> Span | None:
    """A line's own dates: the benefit's when the insurer sent them, else the plan and
    eligibility dates it put on this line."""
    if not isinstance(dates, dict):
        return None
    benefit = _span(dates.get("benefit"))
    if benefit is not None:
        return benefit
    spans = tuple(span for span in (_span(dates.get(kind)) for kind in ("plan", "eligibility")) if span is not None)
    return eligibility.narrowest(spans) if spans else None


def _person_spans(answer: dict, *, for_dependent: bool) -> tuple[Span, ...]:
    dates = None
    if for_dependent and isinstance(answer.get("dependent"), dict):
        dates = answer["dependent"].get("dates")
    if not isinstance(dates, dict) and isinstance(answer.get("subscriber"), dict):
        dates = answer["subscriber"].get("dates")  # insurers may send a dependent back as the subscriber
    if not isinstance(dates, dict):
        return ()
    spans = (_span(dates.get(kind)) for kind in ("plan", "eligibility", "policy"))
    return tuple(span for span in spans if span is not None)


def _span(value: Any) -> Span | None:
    if not isinstance(value, dict):
        return None
    start, end = _date(value.get("start")), _date(value.get("end"))
    return Span(start, end) if start or end else None


def _date(value: Any) -> date | None:
    text = str(value or "").strip()
    if len(text) == 8 and text.isdigit():  # the insurers' own YYYYMMDD, should one come through
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None
