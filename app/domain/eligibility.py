"""Whether a patient's dental insurance covers a visit (owner, 2026-12-07 and 2026-12-15).

FumiSync asks the patient's insurer, through a clearinghouse (app.integrations.eligibility), and
shows the clinic's team one plain answer per visit. This module is the part with no vendor in it:

- Question: what is asked: which insurer, under which clinic's NPI, whose plan, which patient,
  for which day.
- InsurerAnswer: what came back, in the insurers' own standard terms (every clearinghouse carries
  the same X12 271 answer): coverage lines per service, dates, and rejections by their code.
- read(): what FumiSync makes of an answer: a Finding.
- words(): a Finding in plain words for the clinic's team, with what to do about it.

How an answer is read (docs/eligibility_stedi.md, section 4):

1. A rejection is read before anything else. The insurer not answering (42, 80) is no answer at
   all: asked again, never shown as a problem with the patient. A rejection of what was sent
   (wrong member ID, name, date of birth, patient not on the plan) is for the clinic's team to fix
   in its dental system. One about the clinic itself (its NPI not known to the insurer) is for the
   clinic's admin. The rest are FumiSync's own to fix, and say so.
2. Otherwise the dental lines decide: "Dental Care" (35) when the insurer answered for it, else
   any dental service, else the plan's general line (some insurers answer every question with the
   general one). Active on the visit's day is covered. An insurer that names dental benefits
   without a status line is taken as active, as the clearinghouse advises. A plan that lists
   Dental Care itself as not covered, with no dental line saying active, is not covered: its
   general line being active says nothing about teeth (a medical plan entered as the dental one).
3. Dates. A dental line's own dates go before the plan's: a plan can run all year with dental
   starting in July. Of the plan's dates (plan, eligibility, policy), the latest start and the
   earliest end count. A missing end means the insurer sent none, not that coverage has ended.
   An end before the visit, or a start after it, is not covered, and the reason says which.
4. "Pending" statuses and "cannot process" are the insurer not saying yes or no: unsure, never
   shown as not covered.

One paid check per visit (owner, 2026-12-15): nothing here asks twice. Whether to ask again is
for the caller, from Finding.retry.
"""
from dataclasses import dataclass
from datetime import date
from enum import Enum

from app.domain.npi import is_npi


class Outcome(str, Enum):
    COVERED = "covered"
    NOT_COVERED = "not_covered"   # the insurer answered: no coverage on the visit's day
    TO_FIX = "to_fix"             # the insurer could not match what was sent: fixed, then checked again
    UNSURE = "unsure"             # the insurer answered without saying yes or no
    NO_ANSWER = "no_answer"       # nobody answered this time: asked again
    NOT_CHECKED = "not_checked"   # could not be asked, for a reason that is FumiSync's to fix


# Who a rejection is about, when the plan is held by someone other than the patient.
PATIENT, POLICYHOLDER = "patient", "policyholder"
# Who fixes a TO_FIX: the front desk in the dental system, or the clinic's admin in FumiSync's settings.
FRONT_DESK, ADMIN = "front_desk", "admin"

# How the patient is related to the policyholder, when the plan is someone else's.
SPOUSE, CHILD, OTHER_ADULT = "SPOUSE", "CHILD", "OTHER_ADULT"
RELATIONSHIPS = (SPOUSE, CHILD, OTHER_ADULT)

# What a coverage line says.
ACTIVE, INACTIVE, PENDING = "active", "inactive", "pending"

# Where a rejection was raised (the X12 271's levels).
AT_PAYER, AT_PROVIDER, AT_SUBSCRIBER, AT_DEPENDENT = "payer", "provider", "subscriber", "dependent"

DENTAL_CARE = "35"
# The insurers' service type codes for dental work (X12; the clearinghouse's list, read 2026-12-17).
DENTAL_SERVICES = frozenset({"23", "24", "25", "26", "27", "28", "35", "36", "37", "38", "39", "40", "41"})


@dataclass(frozen=True)
class Person:
    first_name: str
    last_name: str
    birth_date: date | None = None


@dataclass(frozen=True)
class Question:
    """One check: is this patient covered for dental care on the day of the visit?

    policyholder holds the plan and member_id is theirs. patient is set only when the patient is
    on that plan with no member ID of their own (a child, a spouse); a patient with their own
    member ID is asked about as the policyholder, with that ID."""
    payer_id: str                    # the insurer, as the clearinghouse knows it
    npi: str                         # the clinic's: insurers only answer a practice they know
    member_id: str
    policyholder: Person
    patient: Person | None = None
    relationship: str | None = None  # one of RELATIONSHIPS, with patient
    visit_on: date | None = None     # None: asked about today
    reference: str = ""              # FumiSync's own, opaque: never a name or a member ID


@dataclass(frozen=True)
class Span:
    start: date | None = None
    end: date | None = None


@dataclass(frozen=True)
class CoverageLine:
    """One coverage status the insurer sent, for one service."""
    state: str               # ACTIVE, INACTIVE or PENDING
    service: str = ""        # the service type code ("35"); "" when the insurer named none
    dental: bool = False
    span: Span | None = None  # the line's own dates, when it has any


@dataclass(frozen=True)
class Rejection:
    code: str            # the insurers' reject reason ("75")
    where: str = ""      # AT_PAYER, AT_PROVIDER, AT_SUBSCRIBER or AT_DEPENDENT
    follow_up: str = ""  # the insurers' follow-up letter ("C", "N", "R", ...), when given


@dataclass(frozen=True)
class InsurerAnswer:
    reference: str = ""                         # the clearinghouse's id for this check
    rejections: tuple[Rejection, ...] = ()
    lines: tuple[CoverageLine, ...] = ()
    spans: tuple[Span, ...] = ()                # the patient's plan, eligibility and policy dates
    dental_benefits: bool = False               # the plan names something it pays for dental work
    dental_excluded: bool = False               # the plan lists Dental Care itself as not covered
    could_not_process: bool = False             # the insurer said it could not answer part of the question


@dataclass(frozen=True)
class Finding:
    outcome: Outcome
    reason: str                    # one of REASONS
    whose: str = PATIENT           # PATIENT or POLICYHOLDER: whose detail a TO_FIX is about
    starts: date | None = None     # the coverage dates the insurer gave, when they matter
    ends: date | None = None
    retry: bool = False            # worth asking again by itself, with nothing changed

    @property
    def fixed_by(self) -> str | None:
        """Who can fix a TO_FIX; None for every other outcome."""
        if self.outcome != Outcome.TO_FIX:
            return None
        return ADMIN if self.reason in FOR_THE_ADMIN else FRONT_DESK


# ------------------------------------------------------------------ reasons

COVERED = "covered"
INACTIVE_PLAN = "inactive"
DENTAL_NOT_COVERED = "dental_not_covered"
COVERAGE_ENDS = "coverage_ends"
STARTS_LATER = "starts_later"
MEMBER_NOT_FOUND = "member_not_found"
MEMBER_ID = "member_id"
NAME = "name"
BIRTH_DATE = "birth_date"
BIRTH_DATE_MISSING = "birth_date_missing"
DUPLICATE_MEMBER = "duplicate_member"
PATIENT_NOT_ON_PLAN = "patient_not_on_plan"
NOT_ON_PLAN = "not_on_plan"
DETAILS_MISSING = "details_missing"
CLINIC_NOT_RECOGNISED = "clinic_not_recognised"
NPI_MISSING = "npi_missing"
CALL_INSURER = "call_insurer"
INSURER_CHECKING = "insurer_checking"
NOT_SAID = "not_said"
INSURER_NOT_ANSWERING = "insurer_not_answering"
CHECK_DELAYED = "check_delayed"
INSURER_UNREACHABLE = "insurer_unreachable"
INSURER_UNKNOWN = "insurer_unknown"
INSURER_NOT_MATCHED = "insurer_not_matched"
NOT_CONNECTED = "not_connected"
REQUEST_PROBLEM = "request_problem"

# INSURER_NOT_MATCHED: FumiSync could not tell which insurance company a carrier in the clinic's
# dental system is (app.domain.insurers); the clinic's admin chooses it once.
FOR_THE_ADMIN = frozenset({CLINIC_NOT_RECOGNISED, NPI_MISSING, INSURER_NOT_MATCHED})

# The insurer is not answering now. 42 only with a follow-up that allows asking again (below).
NOT_ANSWERING = frozenset({"42", "80"})
# 42 with one of these follow-ups is a problem with the request, and comes back the same every time.
DO_NOT_ASK_AGAIN = frozenset({"C", "N", "S"})
# The clearinghouse could not route the check to this insurer: the insurer's id, or their link.
UNREACHABLE = frozenset({"79", "T4"})
# About the clinic: its NPI is not known to the insurer, or not enrolled with it for this.
ABOUT_THE_CLINIC = frozenset({"41", "43", "44", "45", "46", "47", "48", "50", "51", "52", "53", "97"})
# The insurer will only settle these by phone.
BY_PHONE = frozenset({"35", "49", "61", "98", "AO", "E8"})
# About the member's details, by code: what the front desk fixes in the dental system.
MEMBER_DETAILS = {
    "72": MEMBER_ID, "73": NAME, "65": NAME, "71": BIRTH_DATE, "60": BIRTH_DATE, "58": BIRTH_DATE_MISSING,
    "75": MEMBER_NOT_FOUND, "76": DUPLICATE_MEMBER, "68": DUPLICATE_MEMBER,
    "67": PATIENT_NOT_ON_PLAN, "77": PATIENT_NOT_ON_PLAN, "78": NOT_ON_PLAN,
    "15": DETAILS_MISSING, "33": DETAILS_MISSING, "64": DETAILS_MISSING,
}
# When an answer carries several rejections, the one staff can act on soonest is shown.
SHOWN_FIRST = (MEMBER_NOT_FOUND, MEMBER_ID, NAME, BIRTH_DATE, BIRTH_DATE_MISSING, PATIENT_NOT_ON_PLAN, NOT_ON_PLAN,
               DUPLICATE_MEMBER, DETAILS_MISSING)

REASONS = frozenset({
    COVERED, INACTIVE_PLAN, DENTAL_NOT_COVERED, COVERAGE_ENDS, STARTS_LATER, MEMBER_NOT_FOUND, MEMBER_ID, NAME, BIRTH_DATE,
    BIRTH_DATE_MISSING, DUPLICATE_MEMBER, PATIENT_NOT_ON_PLAN, NOT_ON_PLAN, DETAILS_MISSING, CLINIC_NOT_RECOGNISED,
    NPI_MISSING, CALL_INSURER, INSURER_CHECKING, NOT_SAID, INSURER_NOT_ANSWERING, CHECK_DELAYED, INSURER_UNREACHABLE,
    INSURER_UNKNOWN, INSURER_NOT_MATCHED, NOT_CONNECTED, REQUEST_PROBLEM,
})


# ------------------------------------------------------------------ before asking

def missing(question: Question) -> Finding | None:
    """What stops this question being asked at all, if anything: a check that is sure to be
    rejected is still paid for, so it is not sent."""
    if not question.payer_id.strip():
        return Finding(Outcome.NOT_CHECKED, INSURER_UNKNOWN)
    if not is_npi(question.npi):
        return Finding(Outcome.TO_FIX, NPI_MISSING)
    holder, whose = question.policyholder, POLICYHOLDER if question.patient is not None else PATIENT
    if not question.member_id.strip() or not holder.first_name.strip() or not holder.last_name.strip():
        return Finding(Outcome.TO_FIX, DETAILS_MISSING, whose=whose)
    if holder.birth_date is None:
        return Finding(Outcome.TO_FIX, BIRTH_DATE_MISSING, whose=whose)
    patient = question.patient
    if patient is not None:
        if not patient.first_name.strip() or not patient.last_name.strip():
            return Finding(Outcome.TO_FIX, DETAILS_MISSING)
        if patient.birth_date is None:  # many insurers cannot find a dependent without it
            return Finding(Outcome.TO_FIX, BIRTH_DATE_MISSING)
    return None


def date_to_ask_about(visit_on: date | None, today: date) -> date | None:
    """The day to name in the question; None leaves it out, and the insurer answers for its own
    today. Insurers answer for days up to the end of the current month, and may reject a later
    one (a rejection that is still paid for): a visit next month is asked about as of today, and
    the dates in the answer say whether coverage reaches the visit."""
    if visit_on is None or (visit_on.year, visit_on.month) > (today.year, today.month):
        return None
    return visit_on


# ------------------------------------------------------------------ reading an answer

def read(answer: InsurerAnswer, *, visit_on: date | None, today: date, for_dependent: bool = False) -> Finding:
    """What FumiSync makes of an insurer's answer. for_dependent: the patient was asked about as
    someone on the policyholder's plan (Question.patient was set)."""
    if answer.rejections:
        return _rejected(answer.rejections, for_dependent=for_dependent)
    day = visit_on or today
    dental = _dental(answer.lines)
    if answer.dental_excluded and not any(line.state == ACTIVE for line in dental):
        return Finding(Outcome.NOT_COVERED, DENTAL_NOT_COVERED)
    lines = dental or list(answer.lines)
    active = [line for line in lines if line.state == ACTIVE]
    if not active:
        if any(line.state == PENDING for line in lines):
            return Finding(Outcome.UNSURE, INSURER_CHECKING)
        if lines:
            return Finding(Outcome.NOT_COVERED, INACTIVE_PLAN)
        if not answer.dental_benefits or answer.could_not_process:
            return Finding(Outcome.UNSURE, NOT_SAID)
        active = [CoverageLine(ACTIVE)]  # dental benefits named with no status line: taken as active
    plan = narrowest(answer.spans)
    windows = [line.span or plan for line in active]
    for window in windows:
        if _holds(window, day):
            return Finding(Outcome.COVERED, COVERED, starts=window.start, ends=window.end)
    # No active line reaches the visit: the one that comes closest gives the reason.
    ended = [window for window in windows if window.end is not None and window.end < day]
    if ended:
        last = max(ended, key=lambda window: window.end)
        return Finding(Outcome.NOT_COVERED, COVERAGE_ENDS, starts=last.start, ends=last.end)
    first = min(windows, key=lambda window: window.start)
    return Finding(Outcome.NOT_COVERED, STARTS_LATER, starts=first.start, ends=first.end)


# What an insurer itself said about a member. Only such an answer counts for the same question
# asked again (domain.check_timing): "nobody answered" and "FumiSync could not ask" are asked anew.
INSURER_SAID = frozenset({Outcome.COVERED, Outcome.NOT_COVERED, Outcome.TO_FIX, Outcome.UNSURE})
# What the clinic's team can act on before the patient arrives: the visit "needs fixing". An insurer
# not answering, and what FumiSync could not ask, are not: nothing the team does changes them.
NEEDS_FIXING = frozenset({Outcome.NOT_COVERED, Outcome.TO_FIX, Outcome.UNSURE})


def on_day(finding: Finding, day: date) -> Finding:
    """An answer already taken, read for another day: a Quick check that counts as the check of
    a visit booked afterwards (app.domain.check_timing). Only what the insurer's dates decide can
    differ: coverage that held on the day asked about may end before this one, or begin after it.
    Any other finding stands as it is."""
    if finding.outcome != Outcome.COVERED and finding.reason not in (COVERAGE_ENDS, STARTS_LATER):
        return finding
    window = Span(start=finding.starts, end=finding.ends)
    if _holds(window, day):
        return Finding(Outcome.COVERED, COVERED, starts=window.start, ends=window.end)
    reason = COVERAGE_ENDS if window.end is not None and window.end < day else STARTS_LATER
    return Finding(Outcome.NOT_COVERED, reason, starts=window.start, ends=window.end)


def _dental(lines: tuple[CoverageLine, ...]) -> list[CoverageLine]:
    """The lines about dental work: Dental Care's own when the insurer sent any, else any dental service's."""
    return [line for line in lines if line.service == DENTAL_CARE] or [line for line in lines if line.dental]


def narrowest(spans: tuple[Span, ...]) -> Span:
    """Several date ranges for one thing, as one: the latest start and the earliest end."""
    starts = [span.start for span in spans if span.start is not None]
    ends = [span.end for span in spans if span.end is not None]
    return Span(start=max(starts) if starts else None, end=min(ends) if ends else None)


def _holds(window: Span, day: date) -> bool:
    return (window.start is None or window.start <= day) and (window.end is None or day <= window.end)


def _rejected(rejections: tuple[Rejection, ...], *, for_dependent: bool) -> Finding:
    codes = {rejection.code for rejection in rejections}
    not_answering = [rejection for rejection in rejections if rejection.code in NOT_ANSWERING]
    if any(rejection.code == "42" and rejection.follow_up in DO_NOT_ASK_AGAIN for rejection in not_answering):
        return Finding(Outcome.NOT_CHECKED, REQUEST_PROBLEM)
    if not_answering:
        return Finding(Outcome.NO_ANSWER, INSURER_NOT_ANSWERING, retry=True)
    about_member = {}
    for rejection in rejections:
        reason = MEMBER_DETAILS.get(rejection.code)
        if rejection.code == "15" and rejection.where == AT_PROVIDER:
            reason = None  # the insurer wants more about the clinic than its NPI: FumiSync's to send
        if reason is not None:
            about_member.setdefault(reason, rejection)
    for reason in SHOWN_FIRST:
        if reason in about_member:
            # A rejection at the subscriber's level is about the policyholder: someone else than
            # the patient when the patient is on their plan.
            whose = POLICYHOLDER if for_dependent and about_member[reason].where == AT_SUBSCRIBER else PATIENT
            return Finding(Outcome.TO_FIX, reason, whose=whose)
    if codes & ABOUT_THE_CLINIC:
        return Finding(Outcome.TO_FIX, CLINIC_NOT_RECOGNISED)
    if codes & BY_PHONE:
        return Finding(Outcome.TO_FIX, CALL_INSURER)
    if codes & UNREACHABLE:
        return Finding(Outcome.NOT_CHECKED, INSURER_UNREACHABLE)
    # Everything else is about how the question was put (a date, a code, a field an insurer
    # wants that FumiSync does not send yet): nothing the clinic can fix.
    return Finding(Outcome.NOT_CHECKED, REQUEST_PROBLEM)


# ------------------------------------------------------------------ plain words

@dataclass(frozen=True)
class Words:
    headline: str
    detail: str
    steps: tuple[str, ...] = ()


def words(finding: Finding, *, insurer: str, system: str, visit_on: date | None, today: date,
          typed: bool = False, own_plan: bool = True) -> Words:
    """A finding in the clinic team's words. insurer: the insurance company's name as staff know
    it. system: the clinic's dental system, by its own name (never a fixed one: clinics choose
    theirs). visit_on: the day of the visit; None for a Quick check, which has no visit. typed:
    the question was typed from an insurance card, for someone who is not in the dental system:
    what can be wrong is the card or what was typed, so nothing is to be fixed in the system.
    own_plan: the card was typed as the patient's own. No patient detail is ever part of these
    words."""
    insurer, system = insurer.strip() or "The insurer", system.strip() or "your dental system"
    day = visit_on or today
    holder = finding.whose == POLICYHOLDER
    theirs = "the policyholder's" if holder else "the patient's"
    again = "Check again." if typed else "Press Check again."
    reason = finding.reason
    if typed:
        from_card = _from_a_card(finding, insurer=insurer, theirs=theirs, holder=holder, own_plan=own_plan)
        if from_card is not None:
            return from_card
    if reason == COVERED:
        until = f" It runs until {_day(finding.ends)}." if finding.ends else ""
        return Words("Covered", f"{insurer} shows active dental coverage.{until}")
    if reason == INACTIVE_PLAN:
        return Words(f"{insurer} says this plan is not active",
                     f"The plan on file in {system} is no longer active with {insurer}.",
                     ("Ask the patient for their current insurance card.", f"Add the new plan in {system}.", again))
    if reason == DENTAL_NOT_COVERED:
        return Words(f"{insurer} says this plan doesn't cover dental care",
                     f"{insurer} found the member, and answered that dental care is not covered under the plan on "
                     f"file in {system}.",
                     ("Ask the patient for their dental insurance card.", f"Add the dental plan in {system}.", again))
    if reason == COVERAGE_ENDS and finding.ends is not None:
        ask = (f"Ask the patient whether the plan continues after {_day(finding.ends)}, or for their new card.",
               *(("Check again with the new card if there is one.",) if typed else
                 (f"Add the new plan in {system} if there is one.", again)))
        if finding.ends < today:
            return Words(f"Coverage ended on {_day(finding.ends)}", f"{insurer} says this plan is no longer active.", ask)
        return Words(f"Coverage ends on {_day(finding.ends)}, before the visit",
                     f"{insurer} shows this plan ending on {_day(finding.ends)}. The visit is on {_day(day)}.", ask)
    if reason == STARTS_LATER and finding.starts is not None:
        if visit_on is None:  # a Quick check: there is no visit to speak of
            return Words(f"Coverage starts on {_day(finding.starts)}",
                         f"{insurer} shows this plan starting on {_day(finding.starts)}. It is not active today.",
                         (f"Ask the patient how they are covered before {_day(finding.starts)}: another plan, or "
                          "paying themselves.", f"Add that plan in {system} if there is one.", again))
        return Words(f"Coverage starts on {_day(finding.starts)}, after the visit",
                     f"{insurer} shows this plan starting on {_day(finding.starts)}. The visit is on {_day(day)}.",
                     (f"Ask the patient how the visit is covered before {_day(finding.starts)}: another plan, or "
                      "paying themselves.", f"Add that plan in {system} if there is one.", again))
    if reason == MEMBER_NOT_FOUND:
        return Words(f"{insurer} can't find this member",
                     f"The member ID, name or date of birth in {system} doesn't match {insurer}'s records.",
                     ("Compare the member ID, name and date of birth with the insurance card.",
                      f"Fix what differs in {system}.", again))
    if reason == MEMBER_ID:
        return Words(f"The member ID doesn't match {insurer}'s records",
                     f"{insurer} doesn't recognise the member ID in {system}.",
                     ("Read the member ID off the card again. Letters and zeros matter.",
                      "Leave out the card issuer's number if it is printed before the ID (it starts 80840).",
                      f"Fix it in {system}.", again))
    if reason == NAME:
        return Words(f"{theirs.capitalize()} name doesn't match the card" if holder else "The name doesn't match the card",
                     f"{insurer} matches the name exactly as it is printed on the insurance card.",
                     ("Use the full name as printed on the card: no nicknames or titles.",
                      f"Fix it in {system}.", again))
    if reason == BIRTH_DATE:
        detail = (f"The plan is held by someone else. Their date of birth in {system} differs from {insurer}'s records."
                  if holder else f"The date of birth in {system} differs from {insurer}'s records.")
        return Words(f"{theirs.capitalize()} date of birth doesn't match" if holder else "The date of birth doesn't match",
                     detail, (f"Check {theirs} date of birth against the card, or with the patient.",
                              f"Fix it in {system} if it differs.", again))
    if reason == BIRTH_DATE_MISSING:
        return Words(f"{theirs.capitalize()} date of birth is missing",
                     f"{insurer} needs {theirs} date of birth to find the member.",
                     (f"Add it in {system}.", again))
    if reason == DUPLICATE_MEMBER:
        return Words(f"{insurer} has more than one member with this ID",
                     f"{insurer} can't tell which member this is from the ID in {system}.",
                     (f"Call {insurer} to confirm the member ID.", f"Fix it in {system} if it differs.", again))
    if reason == PATIENT_NOT_ON_PLAN:
        return Words("The policyholder was found, but not this patient",
                     f"{insurer} found the plan, but not the patient on it as {system} has them.",
                     ("Check the patient's name and date of birth against the card.",
                      f"If the patient has a member ID of their own, enter it on their plan in {system}.", again))
    if reason == NOT_ON_PLAN:
        return Words("Not on this plan",
                     f"{insurer} found the member, but not on the group or plan in {system}.",
                     ("Check the member ID and the group number against the card.",
                      f"Fix what differs in {system}.", again))
    if reason == DETAILS_MISSING:
        return Words("Not enough details to find the member",
                     f"{insurer} needs the member ID, the name and the date of birth together.",
                     (f"Add what is missing on the plan in {system}.", again))
    if reason == NPI_MISSING:
        return Words("The clinic's NPI is missing",
                     "Insurers only answer a practice they know, by its 10-digit NPI.",
                     ("Ask the clinic's admin to add the NPI in Settings, under Eligibility.", again))
    if reason == CLINIC_NOT_RECOGNISED:
        return Words(f"{insurer} doesn't recognise the clinic",
                     f"{insurer} has no record of the clinic's NPI for these checks, or wants the clinic to enrol "
                     "with it first.",
                     ("Ask the clinic's admin to check the NPI in Settings, under Eligibility.",
                      f"If the NPI is right, the clinic calls {insurer}'s provider line to be set up.", again))
    if reason == INSURER_NOT_MATCHED:
        return Words("This insurer needs choosing once",
                     f"FumiSync could not tell which insurance company \"{insurer}\" in {system} is. Once it is "
                     "chosen, every patient with this insurer is checked.",
                     ("Ask the clinic's admin to choose the insurer in Settings, under Eligibility.", again))
    if reason == CALL_INSURER:
        return Words(f"{insurer} needs a call about this patient",
                     f"{insurer} answered that it can't settle this one online.",
                     (f"Call {insurer} with the member ID.",))
    if reason == INSURER_CHECKING:
        return Words(f"{insurer} is still confirming this coverage",
                     f"{insurer} answered without a yes or a no: the coverage is under review on its side.",
                     (f"Call {insurer}, or check again later." if typed else
                      f"Call {insurer} if the visit is soon, or press Check again later.",))
    if reason == NOT_SAID:
        return Words(f"{insurer} didn't say whether dental care is covered",
                     f"{insurer} found the member, and answered without a yes or a no for dental care.",
                     (f"Call {insurer} to confirm dental coverage.",))
    if reason == INSURER_NOT_ANSWERING:
        return Words(f"{insurer} isn't answering right now", "FumiSync keeps trying. Nothing needs fixing.")
    if reason == CHECK_DELAYED:
        return Words("This check is taking longer than usual", "FumiSync keeps trying. Nothing needs fixing.")
    # What is left is FumiSync's own to fix (the insurer's id, the connection, how the question
    # was put): never worded as the clinic's problem.
    return Words("FumiSync couldn't check this one",
                 "The problem is on FumiSync's side, not with the patient's details.",
                 (f"You can confirm coverage with {insurer} directly meanwhile.",))


def _from_a_card(finding: Finding, *, insurer: str, theirs: str, holder: bool, own_plan: bool) -> Words | None:
    """The words for a question typed from an insurance card, where they differ from a patient's
    on file: each speaks of the card and of what was typed, and ends with checking again. None:
    the words are the same either way."""
    reason = finding.reason
    if reason == INACTIVE_PLAN:
        return Words(f"{insurer} says this plan is not active",
                     f"The plan on this card is no longer active with {insurer}.",
                     ("Ask the patient for their current insurance card.", "Check again with the new card."))
    if reason == DENTAL_NOT_COVERED:
        return Words(f"{insurer} says this plan doesn't cover dental care",
                     f"{insurer} found the member, and answered that dental care is not covered under this plan.",
                     ("Ask the patient for their dental insurance card.", "Check again with that card."))
    if reason == STARTS_LATER and finding.starts is not None:
        return Words(f"Coverage starts on {_day(finding.starts)}",
                     f"{insurer} shows this plan starting on {_day(finding.starts)}. It is not active today.",
                     (f"Ask the patient how they are covered before {_day(finding.starts)}: another plan, or "
                      "paying themselves.", "Check again with that plan's card if there is one."))
    if reason == MEMBER_NOT_FOUND:
        someone_else = (("If a parent or spouse holds the plan, choose Someone else and type their details too.",)
                        if own_plan else ())
        return Words(f"{insurer} can't find this member",
                     f"The member ID, name or date of birth typed doesn't match {insurer}'s records.",
                     ("Compare the member ID, name and date of birth with the insurance card.", *someone_else,
                      "Correct what differs, and check again."))
    if reason == MEMBER_ID:
        return Words(f"The member ID doesn't match {insurer}'s records",
                     f"{insurer} doesn't recognise the member ID typed.",
                     ("Read the member ID off the card again. Letters and zeros matter.",
                      "Leave out the card issuer's number if it is printed before the ID (it starts 80840).",
                      "Correct it, and check again."))
    if reason == NAME:
        return Words(f"{theirs.capitalize()} name doesn't match the card" if holder else "The name doesn't match the card",
                     f"{insurer} matches the name exactly as it is printed on the insurance card.",
                     ("Use the full name as printed on the card: no nicknames or titles.",
                      "Correct it, and check again."))
    if reason == BIRTH_DATE:
        detail = (f"The plan is held by someone else. Their date of birth as typed differs from {insurer}'s records."
                  if holder else f"The date of birth typed differs from {insurer}'s records.")
        return Words(f"{theirs.capitalize()} date of birth doesn't match" if holder else "The date of birth doesn't match",
                     detail, (f"Check {theirs} date of birth against the card, or with the patient.",
                              "Correct it if it differs, and check again."))
    if reason == BIRTH_DATE_MISSING:
        return Words(f"{theirs.capitalize()} date of birth is missing",
                     f"{insurer} needs {theirs} date of birth to find the member.",
                     (f"Type {theirs} date of birth, and check again.",))
    if reason == DUPLICATE_MEMBER:
        return Words(f"{insurer} has more than one member with this ID",
                     f"{insurer} can't tell which member this is from the ID typed.",
                     (f"Call {insurer} to confirm the member ID.", "Correct it if it differs, and check again."))
    if reason == PATIENT_NOT_ON_PLAN:
        return Words("The policyholder was found, but not this patient",
                     f"{insurer} found the plan, but not the patient on it as typed.",
                     ("Check the patient's name and date of birth against the card.",
                      "If the patient has a member ID of their own, type it and check them as the one who holds "
                      "the policy."))
    if reason == NOT_ON_PLAN:
        return Words("Not on this plan",
                     f"{insurer} found the member, but not on this plan.",
                     ("Check the member ID against the card.", "Correct it if it differs, and check again."))
    if reason == DETAILS_MISSING:
        return Words("Not enough details to find the member",
                     f"{insurer} needs the member ID, the name and the date of birth together.",
                     ("Type all three as they are printed on the card, and check again.",))
    return None


def _day(value: date) -> str:
    return f"{value:%b} {value.day}, {value.year}"
