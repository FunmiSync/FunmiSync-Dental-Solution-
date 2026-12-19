"""When a visit's one eligibility check is asked (app.domain.check_timing), and an answer already
taken read for another day (app.domain.eligibility.on_day).

The owner's rule, 2026-12-15: one paid check per visit, never two. Booked more than 2 days ahead:
the last working day before the visit. Booked 2 days or less ahead: at booking. A Quick check for
the same person in that window counts. An insurer that does not answer is asked again by itself.

December 2026: the 14th is a Monday, the 18th a Friday, the 21st a Monday.
"""
from datetime import date, datetime, timedelta
import unittest

from app.domain import check_timing as timing
from app.domain import eligibility as rule
from app.domain.eligibility import Finding, Outcome

MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY = (date(2026, 12, day) for day in (14, 15, 16, 17, 18))
SATURDAY, SUNDAY, NEXT_MONDAY, NEXT_TUESDAY = (date(2026, 12, day) for day in (19, 20, 21, 22))


def at(day: date, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute)


class WhatAnInsurerSaidTests(unittest.TestCase):
    def test_only_an_insurers_own_word_counts_for_the_same_question_asked_again(self):
        self.assertEqual(rule.INSURER_SAID, {Outcome.COVERED, Outcome.NOT_COVERED, Outcome.TO_FIX, Outcome.UNSURE})
        # Nobody answering, and FumiSync not being able to ask, are asked anew.
        self.assertFalse({Outcome.NO_ANSWER, Outcome.NOT_CHECKED} & rule.INSURER_SAID)


class TheLastWorkingDayTests(unittest.TestCase):
    def test_a_weekday_visit_is_the_day_before(self):
        self.assertEqual(timing.last_working_day_before(THURSDAY), WEDNESDAY)
        self.assertEqual(timing.last_working_day_before(TUESDAY), MONDAY)

    def test_a_monday_or_weekend_visit_is_the_friday(self):
        for visit in (SATURDAY, SUNDAY, NEXT_MONDAY):
            with self.subTest(visit=visit):
                self.assertEqual(timing.last_working_day_before(visit), FRIDAY)

    def test_it_crosses_months_and_years(self):
        self.assertEqual(timing.last_working_day_before(date(2027, 1, 1)), date(2026, 12, 31))   # a Friday: Thursday
        self.assertEqual(timing.last_working_day_before(date(2027, 2, 1)), date(2027, 1, 29))    # a Monday: Friday


class WhenACheckIsDueTests(unittest.TestCase):
    def test_booked_more_than_two_days_ahead_it_is_the_last_working_day_before_at_the_check_hour(self):
        self.assertEqual(timing.due(NEXT_TUESDAY, at(MONDAY)), datetime(2026, 12, 21, 7, 0))
        self.assertEqual(timing.due(THURSDAY, at(MONDAY)), datetime(2026, 12, 16, 7, 0))
        # Booked months ahead: still the day before, never the day it was booked.
        self.assertEqual(timing.due(NEXT_TUESDAY, datetime(2026, 6, 1, 9, 0)), datetime(2026, 12, 21, 7, 0))

    def test_a_monday_visit_is_checked_on_friday(self):
        self.assertEqual(timing.due(NEXT_MONDAY, at(MONDAY)), datetime(2026, 12, 18, 7, 0))

    def test_a_visit_nobody_knows_the_booking_time_of_is_taken_as_booked_long_ago(self):
        # It was in both systems before FumiSync was: the last working day before, never "now".
        self.assertEqual(timing.due(THURSDAY, None), datetime(2026, 12, 16, 7, 0))
        self.assertEqual(timing.due(NEXT_MONDAY, None, check_hour=6), datetime(2026, 12, 18, 6, 0))

    def test_booked_two_days_or_less_ahead_it_is_at_booking(self):
        for visit in (MONDAY, TUESDAY, WEDNESDAY):  # the same day, the next, two days on
            with self.subTest(visit=visit):
                self.assertEqual(timing.due(visit, at(MONDAY, 15, 42)), at(MONDAY, 15, 42))
        self.assertEqual(timing.due(THURSDAY, at(MONDAY, 15, 42)), datetime(2026, 12, 16, 7, 0))  # three days: not yet

    def test_two_days_are_calendar_days_not_hours(self):
        # 23:50 on Monday for 08:00 on Wednesday is two days ahead, though under 48 hours.
        self.assertEqual(timing.due(WEDNESDAY, at(MONDAY, 23, 50)), at(MONDAY, 23, 50))
        # 00:10 on Monday for Thursday is three days ahead, though the check falls due in hours.
        self.assertEqual(timing.due(THURSDAY, at(MONDAY, 0, 10)), datetime(2026, 12, 16, 7, 0))

    def test_booked_on_friday_for_monday_is_due_that_friday_morning_so_at_once_by_the_afternoon(self):
        # Three days ahead, but the last working day before is the day it was booked.
        self.assertEqual(timing.due(NEXT_MONDAY, at(FRIDAY, 15)), datetime(2026, 12, 18, 7, 0))
        self.assertLess(timing.due(NEXT_MONDAY, at(FRIDAY, 15)), at(FRIDAY, 15))  # already past: asked now

    def test_the_clinic_chooses_its_check_hour(self):
        for hour in timing.CHECK_HOURS:
            self.assertEqual(timing.due(THURSDAY, at(MONDAY), check_hour=hour), datetime(2026, 12, 16, hour, 0))
        self.assertEqual((timing.CHECK_HOURS, timing.CHECK_HOUR), ((6, 7, 8), 7))

    def test_a_visit_already_past_when_it_reached_fumisync_is_due_when_it_was_booked(self):
        self.assertEqual(timing.due(MONDAY, at(WEDNESDAY)), at(WEDNESDAY))


class AnAnswerThatCountsTests(unittest.TestCase):
    def test_an_answer_from_the_last_two_days_counts(self):
        now = at(WEDNESDAY, 9)
        self.assertTrue(timing.counts(at(WEDNESDAY, 8, 59), now))
        self.assertTrue(timing.counts(at(MONDAY, 9), now))           # two days to the minute
        self.assertFalse(timing.counts(at(MONDAY, 8, 59), now))      # a minute more
        self.assertFalse(timing.counts(at(THURSDAY), now))           # an answer from the future is no answer


class AskingAgainTests(unittest.TestCase):
    def tries(self, *, visit_starts=None, limit=60):
        first = now = at(THURSDAY, 7)
        waits = []
        for asked in range(1, limit):
            again = timing.retry_at(asked, first_asked=first, now=now, visit_starts=visit_starts)
            if again is None:
                break
            waits.append(again - now)
            now = again
        return waits, now - first

    def test_sooner_at_first_then_every_half_hour(self):
        waits, _ = self.tries()
        minutes = [int(wait.total_seconds() // 60) for wait in waits]
        self.assertEqual(minutes[:6], [1, 2, 5, 15, 30, 30])
        self.assertEqual(set(minutes[4:]), {30})

    def test_it_stops_after_eight_hours(self):
        waits, lasted = self.tries()
        self.assertLessEqual(lasted, timedelta(hours=8))
        self.assertGreater(lasted, timedelta(hours=7, minutes=30))  # and not before
        self.assertLess(len(waits), 25)                             # about twenty tries, not hundreds

    def test_it_stops_once_the_visit_starts(self):
        _, lasted = self.tries(visit_starts=at(THURSDAY, 9))
        self.assertLess(lasted, timedelta(hours=2))
        # A try that would land on the visit's start is not made: the patient is in the chair.
        self.assertIsNone(timing.retry_at(1, first_asked=at(THURSDAY, 8), now=at(THURSDAY, 8, 59),
                                          visit_starts=at(THURSDAY, 9)))

    def test_a_count_it_was_never_given_does_not_break_it(self):
        now = at(THURSDAY, 7)
        self.assertEqual(timing.retry_at(0, first_asked=now, now=now, visit_starts=None), now + timedelta(minutes=1))
        self.assertEqual(timing.retry_at(99, first_asked=now, now=now, visit_starts=None), now + timedelta(minutes=30))

    def test_a_try_put_off_is_too_late_after_eight_hours_or_once_the_visit_starts(self):
        # The worker that makes the try may have been down since it was put off.
        first = at(THURSDAY, 7)
        late = dict(first_asked=first, visit_starts=None)
        self.assertFalse(timing.too_late(2, now=at(THURSDAY, 15), **late))         # eight hours to the minute
        self.assertTrue(timing.too_late(2, now=at(THURSDAY, 15, 1), **late))
        self.assertTrue(timing.too_late(5, now=at(FRIDAY, 7), **late))             # a day later
        started = dict(first_asked=first, visit_starts=at(THURSDAY, 9))
        self.assertFalse(timing.too_late(2, now=at(THURSDAY, 8, 59), **started))
        self.assertTrue(timing.too_late(2, now=at(THURSDAY, 9), **started))        # the patient is in the chair

    def test_a_first_try_is_never_too_late_by_this_rule(self):
        # A person's first question is always asked; FumiSync's own is decided by the visit (services.eligibility.checks).
        self.assertFalse(timing.too_late(1, first_asked=at(THURSDAY, 7), now=at(FRIDAY, 7), visit_starts=at(THURSDAY, 9)))
        self.assertFalse(timing.too_late(0, first_asked=at(THURSDAY, 7), now=at(FRIDAY, 7), visit_starts=None))

    def test_every_try_asking_again_puts_off_comes_up_in_time(self):
        # What retry_at schedules is never refused by too_late when it runs on time.
        first = now = at(THURSDAY, 7)
        visit_starts = at(THURSDAY, 13)
        for asked in range(1, 40):
            again = timing.retry_at(asked, first_asked=first, now=now, visit_starts=visit_starts)
            if again is None:
                break
            self.assertFalse(timing.too_late(asked + 1, first_asked=first, now=again, visit_starts=visit_starts))
            now = again
        self.assertIsNone(again)


class AnAnswerReadForAnotherDayTests(unittest.TestCase):
    COVERED = Finding(Outcome.COVERED, rule.COVERED, starts=date(2026, 1, 1), ends=date(2026, 12, 31))

    def test_coverage_that_holds_on_the_visit_stays_covered(self):
        self.assertEqual(rule.on_day(self.COVERED, date(2026, 12, 18)), self.COVERED)
        self.assertEqual(rule.on_day(self.COVERED, date(2026, 12, 31)).outcome, Outcome.COVERED)  # its last day
        open_ended = Finding(Outcome.COVERED, rule.COVERED)
        self.assertEqual(rule.on_day(open_ended, date(2030, 1, 1)), open_ended)  # no end date was sent: none assumed

    def test_coverage_that_ends_before_the_visit_is_not_covered_with_the_date(self):
        read = rule.on_day(self.COVERED, date(2027, 1, 4))
        self.assertEqual((read.outcome, read.reason, read.ends), (Outcome.NOT_COVERED, rule.COVERAGE_ENDS, date(2026, 12, 31)))

    def test_coverage_that_starts_after_the_visit_is_not_covered_yet(self):
        later = Finding(Outcome.COVERED, rule.COVERED, starts=date(2027, 1, 1))
        read = rule.on_day(later, date(2026, 12, 30))
        self.assertEqual((read.outcome, read.reason, read.starts), (Outcome.NOT_COVERED, rule.STARTS_LATER, date(2027, 1, 1)))

    def test_an_answer_about_dates_is_read_again_from_its_dates(self):
        ended = Finding(Outcome.NOT_COVERED, rule.COVERAGE_ENDS, starts=date(2026, 1, 1), ends=date(2026, 12, 20))
        self.assertEqual(rule.on_day(ended, date(2026, 12, 19)).outcome, Outcome.COVERED)   # an earlier visit: still inside
        self.assertEqual(rule.on_day(ended, date(2026, 12, 22)), ended)

    def test_every_other_finding_stands_as_it_is(self):
        for finding in (Finding(Outcome.NOT_COVERED, rule.INACTIVE_PLAN),
                        Finding(Outcome.TO_FIX, rule.MEMBER_ID, whose=rule.POLICYHOLDER),
                        Finding(Outcome.UNSURE, rule.NOT_SAID),
                        Finding(Outcome.NOT_COVERED, rule.DENTAL_NOT_COVERED)):
            with self.subTest(reason=finding.reason):
                self.assertIs(rule.on_day(finding, date(2027, 6, 1)), finding)


if __name__ == "__main__":
    unittest.main()
