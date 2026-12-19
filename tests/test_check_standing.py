"""Which answer a visit stands by, and whether it needs another: the one rule the Eligibility
page, the bell, the morning email, FumiSync's planning and its worker all read a visit with
(app.domain.check_standing; review, 2026-12-19).

Plain values only: no database, no clock.
"""
from dataclasses import dataclass
from datetime import date
from itertools import product
import unittest
from uuid import UUID, uuid4

from app.domain import check_standing
from app.domain import eligibility as rule
from app.domain.check_standing import DONE, DUE, NO_INSURANCE, SELF_PAY, counted, own_turn, reaches, standing
from app.domain.eligibility import Finding, Outcome

WEDNESDAY, THURSDAY, FRIDAY, SATURDAY, MONDAY = (date(2026, 12, day) for day in (16, 17, 18, 19, 21))
PATIENT, ANOTHER, ADA = uuid4(), uuid4(), uuid4()


@dataclass
class Check:
    """What the rule reads of a saved check."""
    visit_on: date | None
    outcome: str | None
    reason: str | None = None
    state: str = DONE
    patient_id: UUID | None = PATIENT
    asked_by: UUID | None = None
    own_turn: int = 0
    whose: str | None = None
    starts_on: date | None = None
    ends_on: date | None = None


def covered(day, *, starts=None, ends=None, **more) -> Check:
    return Check(day, "covered", rule.COVERED, starts_on=starts, ends_on=ends, **more)


def to_fix(day, **more) -> Check:
    return Check(day, "to_fix", rule.MEMBER_NOT_FOUND, **more)


def no_answer(day, **more) -> Check:
    return Check(day, "no_answer", rule.INSURER_UNREACHABLE, **more)


def waiting(day, **more) -> Check:
    return Check(day, None, state=DUE, **more)


def stands(checks, day=FRIDAY, patient=PATIENT):
    return standing(checks, patient_id=patient, day=day)


def shown(found) -> str:
    """A standing as the page would name it."""
    if found.check is None:
        return "unchecked"
    if found.check.state == DUE:
        return "checking"
    if found.check.outcome in (SELF_PAY, NO_INSURANCE):
        return found.check.outcome
    return found.finding.outcome.value


class WhoACheckIsAboutTests(unittest.TestCase):
    def test_an_answer_is_about_the_patient_who_was_asked_about(self):
        self.assertTrue(check_standing.is_about(covered(FRIDAY), PATIENT))
        self.assertFalse(check_standing.is_about(covered(FRIDAY), ANOTHER))
        self.assertFalse(check_standing.is_about(covered(FRIDAY, patient_id=None), None))

    def test_a_check_still_waiting_is_the_visits_whoever_it_is_for(self):
        self.assertTrue(check_standing.is_about(waiting(FRIDAY), ANOTHER))

    def test_a_visit_given_to_another_patient_stands_by_nothing_of_the_first(self):
        found = stands([covered(FRIDAY)], patient=ANOTHER)
        self.assertEqual((found.check, found.earlier, found.owed), (None, None, True))


class WhichDayAnAnswerSpeaksForTests(unittest.TestCase):
    def test_covered_speaks_for_the_day_that_was_asked_about(self):
        self.assertTrue(reaches(Finding(Outcome.COVERED, rule.COVERED), FRIDAY, FRIDAY))

    def test_covered_reaches_a_later_day_only_by_the_insurers_end_date(self):
        self.assertFalse(reaches(Finding(Outcome.COVERED, rule.COVERED), FRIDAY, SATURDAY))
        self.assertFalse(reaches(Finding(Outcome.COVERED, rule.COVERED, starts=date(2026, 1, 1)), FRIDAY, SATURDAY))
        self.assertTrue(reaches(Finding(Outcome.COVERED, rule.COVERED, ends=SATURDAY), FRIDAY, SATURDAY))
        self.assertTrue(reaches(Finding(Outcome.COVERED, rule.COVERED, ends=date(2026, 12, 31)), FRIDAY, MONDAY))

    def test_covered_reaches_an_earlier_day_only_by_the_insurers_start_date(self):
        self.assertFalse(reaches(Finding(Outcome.COVERED, rule.COVERED), FRIDAY, THURSDAY))
        self.assertFalse(reaches(Finding(Outcome.COVERED, rule.COVERED, ends=date(2026, 12, 31)), FRIDAY, THURSDAY))
        self.assertTrue(reaches(Finding(Outcome.COVERED, rule.COVERED, starts=date(2026, 1, 1)), FRIDAY, THURSDAY))

    def test_a_plan_the_insurer_said_ends_on_a_day_covers_that_day(self):
        # Asked about Monday: "coverage ended on Friday". Moved to Friday, the insurer's own date
        # says the plan ran that day; of Thursday it gave no start, and says nothing.
        ended = Finding(Outcome.NOT_COVERED, rule.COVERAGE_ENDS, ends=FRIDAY)
        self.assertTrue(reaches(ended, MONDAY, FRIDAY))
        self.assertFalse(reaches(ended, MONDAY, THURSDAY))
        self.assertTrue(reaches(Finding(Outcome.NOT_COVERED, rule.COVERAGE_ENDS, starts=WEDNESDAY, ends=FRIDAY),
                                MONDAY, THURSDAY))

    def test_a_plan_the_insurer_said_starts_on_a_day_covers_that_day(self):
        later = Finding(Outcome.NOT_COVERED, rule.STARTS_LATER, starts=FRIDAY)
        self.assertTrue(reaches(later, THURSDAY, FRIDAY))
        self.assertFalse(reaches(later, THURSDAY, SATURDAY))

    def test_an_answer_nobody_kept_the_day_of_is_read_as_that_day(self):
        self.assertTrue(reaches(Finding(Outcome.COVERED, rule.COVERED), None, FRIDAY))


class WhereAVisitStandsTests(unittest.TestCase):
    def test_a_visit_with_no_check_is_owed_one(self):
        found = stands([])
        self.assertEqual((shown(found), found.owed), ("unchecked", True))

    def test_a_check_still_waiting_decides_and_nothing_more_is_owed(self):
        found = stands([to_fix(FRIDAY), waiting(FRIDAY)])
        self.assertEqual((shown(found), found.owed, found.finding), ("checking", False, None))
        self.assertFalse(found.needs_fixing)       # being checked again: not counted until it is answered
        self.assertTrue(stands([to_fix(FRIDAY)]).needs_fixing)
        for fine in (covered(FRIDAY), no_answer(FRIDAY), Check(FRIDAY, NO_INSURANCE), Check(FRIDAY, SELF_PAY, asked_by=ADA)):
            self.assertFalse(stands([to_fix(FRIDAY), fine]).needs_fixing, fine.outcome)
        asking_again = Check(FRIDAY, "no_answer", rule.INSURER_UNREACHABLE, state=DUE)
        found = stands([asking_again])
        self.assertEqual((found.check, found.finding.outcome, found.owed), (asking_again, Outcome.NO_ANSWER, False))

    def test_the_newest_check_asked_about_the_visits_day_stands_whatever_it_found(self):
        for newest in (covered(FRIDAY), to_fix(FRIDAY), no_answer(FRIDAY), Check(FRIDAY, NO_INSURANCE)):
            with self.subTest(newest.outcome):
                found = stands([covered(FRIDAY), newest])
                self.assertEqual((found.check, found.owed, found.earlier), (newest, False, None))

    def test_paying_themselves_holds_wherever_the_visit_moves(self):
        said = Check(THURSDAY, SELF_PAY, asked_by=ADA)
        found = stands([covered(THURSDAY), said], day=MONDAY)
        self.assertEqual((found.check, found.owed), (said, False))

    def test_a_person_asking_after_paying_themselves_ends_it(self):
        # Said to pay themselves, then someone pressed Check (the insurer did not answer), then
        # the visit moved: what was said before the check no longer holds.
        nobody = no_answer(THURSDAY, asked_by=ADA)
        found = stands([Check(THURSDAY, SELF_PAY, asked_by=ADA), nobody], day=FRIDAY)
        self.assertEqual((found.check, found.owed), (nobody, True))

    def test_moved_after_covered_with_no_date_the_new_day_has_no_answer(self):
        thursdays = covered(THURSDAY)
        found = stands([thursdays], day=FRIDAY)
        self.assertEqual((shown(found), found.earlier, found.owed), ("unchecked", thursdays, True))

    def test_moved_inside_the_insurers_dates_the_visit_is_still_covered_and_owed_nothing(self):
        thursdays = covered(THURSDAY, ends=date(2026, 12, 31))
        found = stands([thursdays], day=MONDAY)
        self.assertEqual((shown(found), found.check, found.owed), ("covered", thursdays, False))
        self.assertEqual(found.finding.ends, date(2026, 12, 31))

    def test_moved_past_the_insurers_end_date_the_visit_needs_fixing(self):
        found = stands([covered(THURSDAY, ends=FRIDAY)], day=MONDAY)
        self.assertEqual((found.finding.outcome, found.finding.reason, found.needs_fixing, found.owed),
                         (Outcome.NOT_COVERED, rule.COVERAGE_ENDS, True, True))

    def test_what_is_wrong_on_file_is_wrong_on_the_new_day_too(self):
        problem = to_fix(THURSDAY)
        found = stands([problem], day=MONDAY)
        self.assertEqual((found.check, found.needs_fixing), (problem, True))
        # The new day has had no check of its own: FumiSync still makes one when it comes due
        # (the front desk may have corrected the file meanwhile).
        self.assertTrue(found.owed)
        missing = Check(THURSDAY, NO_INSURANCE)
        found = stands([missing], day=MONDAY)
        self.assertEqual((found.check, found.owed), (missing, True))

    def test_a_check_for_another_day_that_heard_nobody_changes_nothing(self):
        fridays = covered(FRIDAY)
        found = stands([fridays, no_answer(SATURDAY)], day=FRIDAY)
        self.assertEqual((found.check, found.owed), (fridays, False))
        nobody = no_answer(THURSDAY)
        found = stands([nobody], day=FRIDAY)
        self.assertEqual((shown(found), found.check, found.owed), ("no_answer", nobody, True))


class MovedAwayAndBackTests(unittest.TestCase):
    """Checked for Friday, moved to Saturday and checked there, then moved back to Friday."""

    def test_the_answer_it_had_for_this_day_stands_again(self):
        # The page used to read only the newest (Saturday's), call the visit unchecked and name a
        # time for a check, while the planning saw Friday's check and made none (review, 2026-12-19).
        fridays = covered(FRIDAY)
        found = stands([fridays, covered(SATURDAY)], day=FRIDAY)
        self.assertEqual((shown(found), found.check, found.owed), ("covered", fridays, False))

    def test_a_problem_found_while_it_was_away_is_shown_and_no_check_is_owed(self):
        problem = to_fix(SATURDAY)
        found = stands([covered(FRIDAY), problem], day=FRIDAY)
        self.assertEqual((found.check, found.needs_fixing, found.owed), (problem, True, False))

    def test_a_problem_this_day_had_is_undone_by_a_newer_answer_that_was_fine(self):
        # Friday: member not found. The file was corrected, the visit moved to Saturday and was
        # found covered there. Back on Friday the old problem is no longer known to be there, and
        # nobody asked about Friday since: unchecked, and FumiSync owes it a check.
        saturdays = covered(SATURDAY)
        found = stands([to_fix(FRIDAY), saturdays], day=FRIDAY)
        self.assertEqual((shown(found), found.earlier, found.owed), ("unchecked", saturdays, True))
        found = stands([Check(FRIDAY, NO_INSURANCE), saturdays], day=FRIDAY)
        self.assertEqual((shown(found), found.owed), ("unchecked", True))

    def test_an_older_covered_for_this_day_stands_behind_a_try_that_heard_nobody(self):
        fridays = covered(FRIDAY)
        found = stands([fridays, no_answer(FRIDAY, asked_by=ADA), covered(SATURDAY)], day=FRIDAY)
        self.assertEqual((found.check, found.owed), (fridays, False))

    def test_dates_given_with_an_older_answer_still_reach(self):
        # Thursday's answer said the plan runs to the end of the year; Saturday's gave no date.
        thursdays = covered(THURSDAY, ends=date(2026, 12, 31))
        found = stands([thursdays, covered(SATURDAY)], day=FRIDAY)
        self.assertEqual((shown(found), found.check, found.owed), ("covered", thursdays, False))

    def test_the_check_owed_again_is_a_new_one_of_fumisyncs_own(self):
        had = [to_fix(FRIDAY), covered(SATURDAY)]
        self.assertEqual(own_turn(had, patient_id=PATIENT, day=FRIDAY), 1)
        self.assertEqual(own_turn(had, patient_id=PATIENT, day=MONDAY), 0)
        self.assertEqual(own_turn(had, patient_id=ANOTHER, day=FRIDAY), 0)
        self.assertEqual(own_turn([to_fix(FRIDAY, asked_by=ADA)], patient_id=PATIENT, day=FRIDAY), 0)  # a person's
        # One more than the last made, never a number another of its checks already has: the
        # database would refuse that one, and the visit would wait for a check for ever.
        self.assertEqual(own_turn([to_fix(FRIDAY, own_turn=2)], patient_id=PATIENT, day=FRIDAY), 3)
        self.assertEqual(own_turn([to_fix(FRIDAY), to_fix(FRIDAY, own_turn=1)], patient_id=PATIENT, day=FRIDAY), 2)


class ThePageAndThePlanningAgreeTests(unittest.TestCase):
    """Every history of up to four checks over two days: the page and the planning never part."""

    KINDS = {
        "covered": lambda day: covered(day),
        "covered to the 31st": lambda day: covered(day, ends=date(2026, 12, 31)),
        "covered from the 1st": lambda day: covered(day, starts=date(2026, 12, 1)),
        "ends before": lambda day: Check(day, "not_covered", rule.COVERAGE_ENDS, ends_on=THURSDAY),
        "to fix": lambda day: to_fix(day),
        "unsure": lambda day: Check(day, "unsure", rule.NOT_SAID),
        "no answer": lambda day: no_answer(day),
        "not checked": lambda day: Check(day, "not_checked", rule.REQUEST_PROBLEM),
        "no insurance": lambda day: Check(day, NO_INSURANCE),
        "self pay": lambda day: Check(day, SELF_PAY, asked_by=ADA),
        "another patient's": lambda day: covered(day, patient_id=ANOTHER),
    }

    def histories(self):
        made = [(name, day) for name in self.KINDS for day in (FRIDAY, SATURDAY)]
        for length in range(0, 4):
            for history in product(made, repeat=length):
                yield [self.KINDS[name](day) for name, day in history], history

    def test_what_is_shown_as_unchecked_is_always_owed_a_check(self):
        for checks, history in self.histories():
            found = stands(checks)
            if found.check is None:
                self.assertTrue(found.owed, history)

    def test_what_is_shown_as_covered_is_never_owed_a_check(self):
        for checks, history in self.histories():
            found = stands(checks)
            if shown(found) == "covered":
                self.assertFalse(found.owed, history)
                # And it is covered by an answer about this day, or by the insurer's own dates.
                asked_today = found.check.visit_on == FRIDAY
                self.assertTrue(asked_today or reaches(check_standing.finding_of(found.check), found.check.visit_on, FRIDAY),
                                history)

    def test_a_check_asked_about_this_day_that_still_stands_is_never_asked_again(self):
        for checks, history in self.histories():
            found = stands(checks)
            if found.check is not None and found.check.visit_on == FRIDAY:
                self.assertFalse(found.owed, history)

    def test_nothing_is_owed_while_a_check_waits_or_the_patient_pays_themselves(self):
        for checks, history in self.histories():
            self.assertFalse(stands(checks + [waiting(FRIDAY)]).owed, history)
            # One waits for the day the visit was on: no second is planned beside it. It is
            # dropped when next taken, and the new day's is planned then.
            self.assertFalse(stands(checks + [waiting(SATURDAY)]).owed, history)
            self.assertFalse(stands(checks + [Check(SATURDAY, SELF_PAY, asked_by=ADA)]).owed, history)

    def test_the_check_that_was_owed_settles_it(self):
        # Whatever the owed check finds, it was asked about this day: it stands, and no further
        # one is owed. Nothing can be planned again and again.
        for checks, history in self.histories():
            if not stands(checks).owed:
                continue
            for answer in (covered(FRIDAY), to_fix(FRIDAY), no_answer(FRIDAY), Check(FRIDAY, NO_INSURANCE)):
                found = stands(checks + [answer])
                self.assertEqual((found.check, found.owed), (answer, False), history)

    def test_another_patients_checks_change_nothing(self):
        for checks, history in self.histories():
            mine = [check for check in checks if check.patient_id == PATIENT]
            self.assertEqual(stands(checks), stands(mine), history)


class CountingAnEarlierAnswerTests(unittest.TestCase):
    FINE = Finding(Outcome.COVERED, rule.COVERED)

    def test_an_answer_about_the_same_day_counts(self):
        for first in (True, False):
            self.assertEqual(counted(self.FINE, asked_for=FRIDAY, day=FRIDAY, first=first).outcome, Outcome.COVERED)

    def test_a_visit_that_had_its_answer_and_moved_is_asked_again(self):
        # The page shows it as "not checked for its new day": the worker must not make it covered
        # again from the very answer the page set aside (review, 2026-12-19).
        self.assertIsNone(counted(self.FINE, asked_for=FRIDAY, day=SATURDAY, first=False))
        self.assertIsNone(counted(self.FINE, asked_for=FRIDAY, day=THURSDAY, first=False))

    def test_unless_the_insurers_own_dates_cover_the_new_day(self):
        dated = Finding(Outcome.COVERED, rule.COVERED, ends=date(2026, 12, 31))
        read = counted(dated, asked_for=FRIDAY, day=MONDAY, first=False)
        self.assertEqual((read.outcome, read.ends), (Outcome.COVERED, date(2026, 12, 31)))

    def test_a_visit_with_no_answer_of_its_own_takes_a_recent_one_about_a_nearby_day(self):
        # The owner's rule (2026-12-15): Quick-checked today, booked for tomorrow, paid for once.
        self.assertEqual(counted(self.FINE, asked_for=THURSDAY, day=FRIDAY, first=True).outcome, Outcome.COVERED)

    def test_a_problem_counts_on_any_day(self):
        missing = Finding(Outcome.TO_FIX, rule.MEMBER_NOT_FOUND)
        for first in (True, False):
            self.assertEqual(counted(missing, asked_for=FRIDAY, day=MONDAY, first=first), missing)

    def test_dates_that_end_before_the_new_day_count_as_not_covered(self):
        dated = Finding(Outcome.COVERED, rule.COVERED, ends=FRIDAY)
        read = counted(dated, asked_for=THURSDAY, day=MONDAY, first=False)
        self.assertEqual((read.outcome, read.reason), (Outcome.NOT_COVERED, rule.COVERAGE_ENDS))


if __name__ == "__main__":
    unittest.main()
