"""Which answer a visit stands by, and whether it needs another (review, 2026-12-19).

One place decides it, for everything that asks: the Eligibility page and the count beside its
name, the bell and the morning email, FumiSync's own planning of checks, and a check that counts
an earlier answer instead of asking the insurer again. They used to decide each for themselves,
and disagreed: a visit moved away and back to a day it had been checked for was shown as
unchecked while nothing planned its check, and a visit shown as "not checked for its new day"
became covered again from the very answer the page had just set aside.

The rules:

1. Who (is_about). A check that has its answer is about the patient who was asked about: a visit
   given to another patient since does not stand by it.
2. Which day (reaches). An answer is about the day that was asked about. "Covered" says the plan
   was active on that day; of another day it says only what the insurer's own dates say: an end
   date on or after a later day, a start date on or before an earlier one. With no such date it
   says nothing of the other day. What is wrong on file is wrong on any day: a member the
   insurer cannot find, a plan it calls inactive, an answer without a yes or a no, no dental plan
   on file. (A plan the insurer says ends, or starts, on a date is read again for the other day
   by that date: domain.eligibility.on_day.) Nobody answering, and what FumiSync could not ask,
   say nothing of any day.
3. Where the visit stands (standing). A check still waiting decides. Else the visit's checks are
   read from the newest back, until one speaks for the day the visit is on now: a check asked
   about this day, a problem found on any day, or "covered" that reaches this day by its dates.
   A newer "covered" for another day does not undo an older "covered" for this one (the visit
   moved away and came back). It does undo an older problem: the file was right when it was
   asked, so the problem is no longer known to be there, and this day has no answer.
4. Whether FumiSync still owes the visit a check of its own (Standing.owed): when nothing waits
   and no check was asked about this day, or the one that was has been undone as in 3. Never
   while the visit is shown as covered, and never after a person said the patient pays
   themselves.
5. Whether an earlier answer may be a new check's answer, instead of asking again (counted): by
   the same reading of days. One allowance, the owner's (2026-12-15): a visit that has no answer
   of its own yet may take an answer from the last two days about a nearby day, so a person who
   was Quick-checked and then booked is not paid for twice. A visit that had its answer and
   then moved is asked for its new day.

Nothing here reads a database or a clock. A check is anything with a state, an outcome, a
reason, whose, starts_on, ends_on, visit_on, patient_id and asked_by (and, for own_turn, its
own_turn): a saved row, or the columns of one.
"""
from dataclasses import dataclass
from datetime import date

from app.domain.eligibility import COVERAGE_ENDS, NEEDS_FIXING, PATIENT, STARTS_LATER, Finding, Outcome, on_day

DUE, DONE, DROPPED = "due", "done", "dropped"
# Results that are not an insurer's finding.
NO_INSURANCE, SELF_PAY = "no_insurance", "self_pay"
# What says nothing of any day: nobody was heard.
_SILENT = frozenset({Outcome.NO_ANSWER, Outcome.NOT_CHECKED})


@dataclass(frozen=True)
class Standing:
    """Where a visit stands on the day it is on now.

    check: the check it stands by; None when none speaks for this day. finding: that check's
    finding read for this day; None for a check still being asked, and for a result that is no
    finding (no insurance on file, paying themselves). earlier: when none speaks for this day,
    the newest check that found the patient covered on another one. owed: FumiSync still owes
    the visit a check of its own for this day."""
    check: object | None = None
    finding: Finding | None = None
    earlier: object | None = None
    owed: bool = False

    @property
    def needs_fixing(self) -> bool:
        """Whether the clinic's team has something to fix for this visit before the patient
        arrives. Never while a check is being asked: that one has no finding yet."""
        return self.finding is not None and self.finding.outcome in NEEDS_FIXING


def is_about(check, patient_id) -> bool:
    """Whether a visit's check says where the visit stands for the patient it is for now.

    A check that has its answer is about the patient who was asked about: a visit given to
    another patient since does not stand by it. A check still waiting has no answer yet: it is the
    visit's, whoever the patient is (a person's follows the visit; FumiSync's own is dropped when
    it comes up, and the new patient gets theirs)."""
    return check.state == DUE or (check.patient_id is not None and check.patient_id == patient_id)


def finding_of(check) -> Finding:
    """A saved answer as the finding it was."""
    return Finding(Outcome(check.outcome), check.reason, whose=check.whose or PATIENT,
                   starts=check.starts_on, ends=check.ends_on)


def reaches(finding: Finding, asked_for: date | None, day: date) -> bool:
    """Whether an answer asked about one day also says the plan covers another: only by what the
    insurer itself vouched for. That is the day it called the plan active on, stretched by its
    own dates: back to a start date, on to an end date. (For a plan it said had ended, or was
    yet to start, the day it vouched for is that end or that start.)

    finding: the answer as it was given, whose dates do not rule the day out (on_day reads it as
    covered on that day)."""
    if finding.reason == COVERAGE_ENDS:
        known = finding.ends
    elif finding.reason == STARTS_LATER:
        known = finding.starts
    else:
        known = asked_for
        if known is None:
            return True  # nobody kept which day was asked about: read as that day
    if known is None:
        return False
    return (finding.starts or known) <= day <= (finding.ends or known)


def standing(checks, *, patient_id, day: date | None) -> Standing:
    """checks: the visit's checks that were not dropped, oldest first. patient_id: who the visit
    is for now. day: the day it is on now (None: the checks are read as they are)."""
    about = [check for check in checks if is_about(check, patient_id)]
    waiting = next((check for check in about if check.state == DUE), None)
    if waiting is not None:
        # The database keeps it to one, and nothing is asked after it.
        nobody_yet = waiting.outcome == Outcome.NO_ANSWER.value
        return Standing(check=waiting, finding=finding_of(waiting) if nobody_yet else None)
    if about and about[-1].outcome == SELF_PAY:
        return Standing(check=about[-1])  # a person's word: it holds wherever the visit moves
    asked_about_today = any(_same_day(check, day) for check in about)
    fine = None    # the newest "covered" for another day whose dates say nothing of this one
    silent = None  # the newest check for another day that heard nobody
    for check in reversed(about):
        if check.outcome == SELF_PAY:
            break  # a person asked for a check after saying so: what came before no longer counts
        said = _said(check)
        if _same_day(check, day):
            if fine is None:
                return Standing(check=check, finding=said)
            if said is not None and said.outcome == Outcome.COVERED:
                return Standing(check=check, finding=said)  # found covered on this very day, and still fine since
            if said is not None and said.outcome in _SILENT:
                continue  # it heard nobody: an older answer for this day may still stand
            break  # a problem found for this day, and a newer answer that was fine: undone
        if said is None:  # no dental plan on file: true on any day
            if fine is None:
                return Standing(check=check, owed=not asked_about_today)
            break
        if said.outcome in _SILENT:
            silent = silent or check
            continue
        read = on_day(said, day)
        if read.outcome != Outcome.COVERED:
            if fine is None:
                return Standing(check=check, finding=read, owed=not asked_about_today)
            break
        if reaches(said, check.visit_on, day):
            return Standing(check=check, finding=read)
        fine = fine or check
    if fine is not None:
        return Standing(earlier=fine, owed=True)
    if silent is not None:
        return Standing(check=silent, finding=finding_of(silent), owed=True)
    return Standing(owed=True)


def counted(finding: Finding, *, asked_for: date | None, day: date, first: bool) -> Finding | None:
    """An earlier answer as the answer of a new check for day; None when the insurer has to be
    asked. finding: what the insurer said then. asked_for: the day it was asked about. first: the
    visit has no answer of its own yet (the owner's allowance, rule 5 above)."""
    read = on_day(finding, day)
    if read.outcome != Outcome.COVERED or reaches(finding, asked_for, day) or first:
        return read
    return None


def own_turn(checks, *, patient_id, day: date) -> int:
    """The number the next check FumiSync makes by itself carries, for this visit, day and
    patient: one more than the last it made (0 for the first). Two runs planning the same one
    give it the same number, and the database keeps one; a check owed again after the first was
    undone is a new one, with a number no earlier one has."""
    made = [check.own_turn for check in checks
            if check.asked_by is None and check.visit_on == day and check.patient_id == patient_id]
    return max(made, default=-1) + 1


def _same_day(check, day: date | None) -> bool:
    return day is None or check.visit_on is None or check.visit_on == day


def _said(check) -> Finding | None:
    """A done check's finding; None when its result is no finding (no dental plan on file)."""
    return None if check.outcome == NO_INSURANCE else finding_of(check)
