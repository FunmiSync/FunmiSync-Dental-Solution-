"""A patient's insurance on file in the clinic's dental system, as a question for the insurer.

    prepared = await insurance.prepare(db, clinic, patient_id, npi=..., visit_on=..., reference=...)

- prepared.question: ready to ask (services.eligibility.checking.check).
- prepared.finding: nothing can be asked yet, and why, in a check's own words: the insurer is one
  the clinic's admin has to choose, the policyholder is missing from the dental system, and so on.
- Neither: there is no dental plan on file. Not a problem to fix: the patient may pay themselves,
  or their insurance was not entered yet. The visit shows "No insurance on file".

One plan is asked about: the patient's primary dental plan (the lowest order among the plans that
are not medical). One paid check per visit (owner, 2026-12-15).

Who is asked about:
- The patient holds the plan, or has a member ID of their own: the patient, by that ID.
- Otherwise the plan is someone else's: the policyholder by their member ID, name and date of
  birth, read from the dental system, and the patient as someone on their plan.

Reading costs the dental system two to four requests (the plans, the patient, the policyholder
when there is one, and, where the insurer's electronic id is kept on a record of its own, that
record: the first time the clinic's insurer is seen, and whenever a person asked for the check). Nothing read is
stored or logged: the question lives only until it is asked. A failure to reach the dental system
or the clearinghouse is raised as it came (app.domain.errors): the caller decides whether to wait.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.domain import eligibility
from app.domain import insurers as insurer_rule
from app.domain.eligibility import Finding, Outcome, Person, Question
from app.domain.errors import RequestRefused
from app.integrations.practice.ports import (
    CoverageOnFile, InsuranceCarrier, PatientDetails, PracticeCarriers, PracticeInsurance,
)
from app.integrations.practice.registry import practice_system_for
from app.models.entities import RegisteredClinics
from app.services.eligibility import insurers


@dataclass(frozen=True)
class Prepared:
    question: Question | None = None
    finding: Finding | None = None
    coverage: CoverageOnFile | None = None  # the plan it is about
    insurer: str = ""                       # the insurer's name, as the clinic's team typed it

    @property
    def no_insurance(self) -> bool:
        """No dental plan is on file for the patient."""
        return self.coverage is None


async def prepare(db, clinic: RegisteredClinics, patient_id: int, *, npi: str, visit_on: date | None,
                  reference: str = "", now: datetime | None = None, waiting: bool = False) -> Prepared:
    """npi: the clinic's own. reference: FumiSync's opaque id for the check, never a name.
    Raises LookupError when FumiSync cannot read insurance from the clinic's dental system."""
    system = practice_system_for(clinic)
    if not isinstance(system, PracticeInsurance):
        raise LookupError(f"FumiSync cannot read insurance from {getattr(system, 'name', 'this dental system')} yet")
    now = now or datetime.now(timezone.utc)
    dental = [coverage for coverage in await system.coverages(patient_id) if not coverage.medical]
    if not dental:
        return Prepared()
    coverage = min(dental, key=lambda plan: plan.order)
    on_plan = dict(coverage=coverage, insurer=coverage.carrier_name)

    insurer = await _insurer(db, clinic, system, coverage, now=now, waiting=waiting)
    if insurer is None:
        return Prepared(finding=Finding(Outcome.NOT_CHECKED, eligibility.INSURER_UNKNOWN), **on_plan)
    if insurer.state != insurer_rule.MATCHED:
        return Prepared(finding=Finding(Outcome.TO_FIX, eligibility.INSURER_NOT_MATCHED), **on_plan)
    if insurer.payer_checks != insurer_rule.CHECKS_SUPPORTED:
        # The clearinghouse cannot carry a check to this insurer (yet): no paid question is sent to find that out.
        return Prepared(finding=Finding(Outcome.NOT_CHECKED, eligibility.INSURER_UNREACHABLE), **on_plan)

    patient = await system.patient(patient_id)
    if patient is None:
        return Prepared(finding=Finding(Outcome.TO_FIX, eligibility.DETAILS_MISSING), **on_plan)
    asked = dict(payer_id=insurer.payer_id, npi=npi, member_id=coverage.member_id, visit_on=visit_on,
                 reference=reference)
    if coverage.relationship is None or coverage.own_member_id:
        return Prepared(question=Question(policyholder=_person(patient), **asked), **on_plan)
    holder = await system.patient(coverage.policyholder_id) if coverage.policyholder_id else None
    if holder is None:
        return Prepared(finding=Finding(Outcome.TO_FIX, eligibility.DETAILS_MISSING, whose=eligibility.POLICYHOLDER),
                        **on_plan)
    relationship = coverage.relationship if coverage.relationship in eligibility.RELATIONSHIPS else None
    return Prepared(question=Question(policyholder=_person(holder), patient=_person(patient),
                                      relationship=relationship, **asked), **on_plan)


async def _insurer(db, clinic, system: PracticeInsurance, coverage: CoverageOnFile, *, now: datetime, waiting: bool):
    """The clinic's row for the plan's insurer; None when the plan names none.

    Where the insurer's electronic id comes from depends on the dental system:
    - with the plan itself (coverage.carrier_payer_id): nothing more is read;
    - on the insurer's own record (PracticeCarriers): that record is read only when the row has to
      be looked up, or a person asked (they may have just corrected it there). In a check FumiSync
      makes by itself, a matched insurer costs the dental system nothing."""
    if coverage.carrier_id is None:
        return None
    if coverage.carrier_payer_id is not None:
        carrier = InsuranceCarrier(carrier_id=coverage.carrier_id, name=coverage.carrier_name,
                                   payer_id=coverage.carrier_payer_id)
        return await insurers.placed(db, clinic.id, carrier, now=now, waiting=waiting)
    row = await insurers.known(db, clinic.id, coverage.carrier_id)
    if insurers.settled(row, name=coverage.carrier_name, now=now, waiting=waiting):
        return row
    carrier = None
    if isinstance(system, PracticeCarriers):
        try:
            carrier = await system.carrier(coverage.carrier_id)
        except RequestRefused:
            # The carrier is gone (NotFound is a refusal too), or the dental system is too old to
            # show one carrier: the name on the plan is gone by.
            carrier = None
    if carrier is None:
        carrier = InsuranceCarrier(carrier_id=coverage.carrier_id, name=coverage.carrier_name, payer_id="")
    return await insurers.placed(db, clinic.id, carrier, now=now, waiting=waiting)


def _person(details: PatientDetails) -> Person:
    try:
        born = date.fromisoformat(details.birth_date) if details.birth_date else None
    except ValueError:
        born = None
    return Person(first_name=details.first_name, last_name=details.last_name, birth_date=born)
