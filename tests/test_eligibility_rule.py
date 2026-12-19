"""Whether a patient's dental insurance covers a visit: the rule with no vendor in it
(app.domain.eligibility).

- What stops a question being asked at all (a check sure to be rejected is still paid for).
- Which day is named in the question.
- How an insurer's answer is read: rejections first, then the dental lines, then the dates.
- The words the clinic's team reads: the insurer's and the dental system's own names, no
  patient detail, and nothing that guesses who the patient is.
"""
from datetime import date
import re
import unittest

from app.domain import eligibility as rule
from app.domain.eligibility import (
    ACTIVE, AT_DEPENDENT, AT_PAYER, AT_PROVIDER, AT_SUBSCRIBER, INACTIVE, PENDING, CoverageLine, Finding,
    InsurerAnswer, Outcome, Person, Question, Rejection, Span,
)

TODAY = date(2026, 12, 17)
VISIT = date(2026, 12, 18)
NPI = "1999999984"  # the clearinghouse's own test NPI: it passes the check digit
HOLDER = Person("Jordan", "Dent", date(1985, 6, 7))
CHILD = Person("Sam", "Dent", date(2015, 3, 2))


def question(**changes) -> Question:
    fields = {"payer_id": "62308", "npi": NPI, "member_id": "U3141592653", "policyholder": HOLDER, "visit_on": VISIT,
              "reference": "chk_1"}
    return Question(**{**fields, **changes})


def dental(state=ACTIVE, *, start=None, end=None, service="35") -> CoverageLine:
    span = Span(start, end) if start or end else None
    return CoverageLine(state=state, service=service, dental=True, span=span)


def general(state=ACTIVE) -> CoverageLine:
    return CoverageLine(state=state, service="30")


def read(*lines, visit=VISIT, today=TODAY, **answer) -> Finding:
    return rule.read(InsurerAnswer(lines=tuple(lines), **answer), visit_on=visit, today=today)


def rejected(*rejections, for_dependent=False) -> Finding:
    return rule.read(InsurerAnswer(rejections=tuple(rejections)), visit_on=VISIT, today=TODAY,
                     for_dependent=for_dependent)


class BeforeAskingTests(unittest.TestCase):
    def test_a_complete_question_is_asked(self):
        self.assertIsNone(rule.missing(question()))
        self.assertIsNone(rule.missing(question(patient=CHILD, relationship=rule.CHILD)))

    def test_an_insurer_fumisync_cannot_name_is_not_asked_and_is_not_the_clinics_to_fix(self):
        stopped = rule.missing(question(payer_id="  "))
        self.assertEqual((stopped.outcome, stopped.reason), (Outcome.NOT_CHECKED, rule.INSURER_UNKNOWN))
        self.assertIsNone(stopped.fixed_by)

    def test_a_missing_or_mistyped_npi_is_for_the_clinics_admin(self):
        for npi in ("", "199999998", "1999999985", "19999x9984", "19999999840"):
            with self.subTest(npi=npi):
                stopped = rule.missing(question(npi=npi))
                self.assertEqual((stopped.outcome, stopped.reason), (Outcome.TO_FIX, rule.NPI_MISSING))
                self.assertEqual(stopped.fixed_by, rule.ADMIN)

    def test_real_shaped_npis_pass_the_check_digit(self):
        for npi in ("1999999984", "1234567893", " 1245319599 "):
            with self.subTest(npi=npi):
                self.assertIsNone(rule.missing(question(npi=npi)))

    def test_missing_member_details_are_for_the_front_desk(self):
        cases = {
            "member id": (question(member_id=" "), rule.DETAILS_MISSING),
            "first name": (question(policyholder=Person("", "Dent", HOLDER.birth_date)), rule.DETAILS_MISSING),
            "last name": (question(policyholder=Person("Jordan", " ", HOLDER.birth_date)), rule.DETAILS_MISSING),
            "birth date": (question(policyholder=Person("Jordan", "Dent")), rule.BIRTH_DATE_MISSING),
        }
        for name, (asked, reason) in cases.items():
            with self.subTest(name):
                stopped = rule.missing(asked)
                self.assertEqual((stopped.outcome, stopped.reason, stopped.whose), (Outcome.TO_FIX, reason, rule.PATIENT))
                self.assertEqual(stopped.fixed_by, rule.FRONT_DESK)

    def test_what_is_missing_says_whose_it_is_when_the_plan_is_someone_elses(self):
        holder = rule.missing(question(policyholder=Person("Jordan", "Dent"), patient=CHILD))
        self.assertEqual((holder.reason, holder.whose), (rule.BIRTH_DATE_MISSING, rule.POLICYHOLDER))
        patient = rule.missing(question(patient=Person("Sam", "Dent")))
        self.assertEqual((patient.reason, patient.whose), (rule.BIRTH_DATE_MISSING, rule.PATIENT))
        nameless = rule.missing(question(patient=Person("", "Dent", CHILD.birth_date)))
        self.assertEqual((nameless.reason, nameless.whose), (rule.DETAILS_MISSING, rule.PATIENT))


class TheDayAskedAboutTests(unittest.TestCase):
    def test_a_visit_this_month_is_asked_about_by_its_day(self):
        self.assertEqual(rule.date_to_ask_about(date(2026, 12, 31), TODAY), date(2026, 12, 31))
        self.assertEqual(rule.date_to_ask_about(TODAY, TODAY), TODAY)

    def test_a_visit_in_a_later_month_leaves_the_day_out(self):
        # Insurers may reject a day past the end of this month, and the rejection is paid for.
        self.assertIsNone(rule.date_to_ask_about(date(2027, 1, 4), TODAY))
        self.assertIsNone(rule.date_to_ask_about(date(2026, 12, 1), date(2026, 11, 30)))

    def test_no_visit_asks_about_today(self):
        self.assertIsNone(rule.date_to_ask_about(None, TODAY))


class ReadingCoverageTests(unittest.TestCase):
    def test_active_dental_care_is_covered(self):
        found = read(dental())
        self.assertEqual((found.outcome, found.reason, found.retry), (Outcome.COVERED, rule.COVERED, False))
        self.assertIsNone(found.fixed_by)

    def test_dental_cares_own_line_decides_over_other_lines(self):
        # Orthodontics inactive and the plan's general line active say nothing about Dental Care.
        self.assertEqual(read(dental(INACTIVE), dental(service="38"), general()).reason, rule.INACTIVE_PLAN)
        self.assertEqual(read(dental(), dental(INACTIVE, service="38"), general(INACTIVE)).outcome, Outcome.COVERED)

    def test_any_dental_service_decides_when_dental_care_has_no_line(self):
        self.assertEqual(read(dental(service="23"), general(INACTIVE)).outcome, Outcome.COVERED)
        self.assertEqual(read(dental(INACTIVE, service="23"), general()).outcome, Outcome.NOT_COVERED)

    def test_the_general_line_decides_when_the_insurer_names_no_dental_one(self):
        self.assertEqual(read(general()).outcome, Outcome.COVERED)
        self.assertEqual(read(general(INACTIVE)).reason, rule.INACTIVE_PLAN)

    def test_a_plan_that_lists_dental_care_as_not_covered_is_not_covered(self):
        # A medical plan entered as the dental one: its general line is active, teeth are not covered.
        found = read(general(), dental_excluded=True)
        self.assertEqual((found.outcome, found.reason), (Outcome.NOT_COVERED, rule.DENTAL_NOT_COVERED))
        # An active dental line says otherwise, and is believed.
        self.assertEqual(read(general(), dental(), dental_excluded=True).outcome, Outcome.COVERED)

    def test_dental_benefits_with_no_status_line_are_taken_as_active(self):
        self.assertEqual(read(dental_benefits=True).outcome, Outcome.COVERED)
        ended = read(dental_benefits=True, spans=(Span(date(2026, 1, 1), date(2026, 11, 30)),))
        self.assertEqual((ended.reason, ended.ends), (rule.COVERAGE_ENDS, date(2026, 11, 30)))

    def test_an_answer_with_nothing_to_go_on_is_unsure_never_not_covered(self):
        for answer in ({}, {"could_not_process": True}, {"dental_benefits": True, "could_not_process": True}):
            with self.subTest(answer=answer):
                found = read(**answer)
                self.assertEqual((found.outcome, found.reason, found.retry), (Outcome.UNSURE, rule.NOT_SAID, False))

    def test_cannot_process_beside_an_active_line_is_covered(self):
        # Insurers answer a code they group under another with "cannot process" and the code they prefer.
        self.assertEqual(read(general(), could_not_process=True).outcome, Outcome.COVERED)

    def test_a_pending_status_is_unsure(self):
        found = read(dental(PENDING))
        self.assertEqual((found.outcome, found.reason, found.retry), (Outcome.UNSURE, rule.INSURER_CHECKING, False))
        self.assertEqual(read(dental(PENDING), dental()).outcome, Outcome.COVERED)
        self.assertEqual(read(dental(PENDING), dental(INACTIVE)).outcome, Outcome.UNSURE)


class ReadingDatesTests(unittest.TestCase):
    YEAR = Span(date(2026, 1, 1), date(2026, 12, 31))

    def test_the_visits_day_inside_the_plans_dates_is_covered_and_the_end_is_kept(self):
        found = read(dental(), spans=(self.YEAR,))
        self.assertEqual((found.outcome, found.starts, found.ends), (Outcome.COVERED, date(2026, 1, 1), date(2026, 12, 31)))

    def test_the_first_and_the_last_day_are_covered(self):
        for day in (date(2026, 1, 1), date(2026, 12, 31)):
            with self.subTest(day=day):
                self.assertEqual(read(dental(), spans=(self.YEAR,), visit=day).outcome, Outcome.COVERED)

    def test_no_end_date_means_none_was_sent_not_that_coverage_ended(self):
        self.assertEqual(read(dental(), spans=(Span(date(2020, 1, 1), None),)).outcome, Outcome.COVERED)
        self.assertEqual(read(dental()).outcome, Outcome.COVERED)

    def test_an_end_before_the_visit_is_not_covered_and_says_when(self):
        found = read(dental(), spans=(Span(date(2026, 1, 1), date(2026, 12, 17)),))
        self.assertEqual((found.outcome, found.reason, found.ends), (Outcome.NOT_COVERED, rule.COVERAGE_ENDS, date(2026, 12, 17)))

    def test_a_start_after_the_visit_is_not_covered_and_says_when(self):
        found = read(dental(), spans=(Span(date(2027, 1, 1), None),))
        self.assertEqual((found.outcome, found.reason, found.starts), (Outcome.NOT_COVERED, rule.STARTS_LATER, date(2027, 1, 1)))

    def test_the_dental_lines_own_dates_go_before_the_plans(self):
        # The plan runs all year; dental starts in July (the clearinghouse's own example).
        july = dental(start=date(2026, 7, 1), end=date(2026, 12, 31))
        self.assertEqual(read(july, spans=(self.YEAR,), visit=date(2026, 3, 3), today=date(2026, 3, 2)).reason,
                         rule.STARTS_LATER)
        self.assertEqual(read(july, spans=(self.YEAR,)).outcome, Outcome.COVERED)
        # And the other way: the line reaches the visit when the plan's dates do not.
        self.assertEqual(read(dental(start=date(2026, 1, 1)), spans=(Span(None, date(2026, 6, 30)),)).outcome,
                         Outcome.COVERED)

    def test_of_several_plan_dates_the_latest_start_and_earliest_end_count(self):
        spans = (Span(date(2026, 1, 1), date(2026, 12, 31)), Span(date(2023, 1, 1), None), Span(None, date(2026, 12, 10)))
        found = read(dental(), spans=spans)
        self.assertEqual((found.reason, found.ends), (rule.COVERAGE_ENDS, date(2026, 12, 10)))
        self.assertEqual(read(dental(), spans=spans, visit=date(2026, 12, 10), today=date(2026, 12, 9)).outcome,
                         Outcome.COVERED)

    def test_one_active_line_that_reaches_the_visit_is_enough(self):
        old = dental(start=date(2025, 1, 1), end=date(2025, 12, 31))
        new = dental(start=date(2026, 1, 1), end=date(2026, 12, 31))
        self.assertEqual(read(old, new).outcome, Outcome.COVERED)
        self.assertEqual(read(old, dental(start=date(2026, 1, 1), end=date(2026, 6, 30))).ends, date(2026, 6, 30))

    def test_a_visit_next_month_is_read_against_the_dates_in_todays_answer(self):
        # Asked on Dec 31 about a Jan 4 visit: the insurer answered for Dec 31.
        asked_on, visit = date(2026, 12, 31), date(2027, 1, 4)
        self.assertEqual(read(dental(), spans=(Span(date(2020, 1, 1), None),), visit=visit, today=asked_on).outcome,
                         Outcome.COVERED)
        ends = read(dental(), spans=(self.YEAR,), visit=visit, today=asked_on)
        self.assertEqual((ends.outcome, ends.reason, ends.ends), (Outcome.NOT_COVERED, rule.COVERAGE_ENDS, date(2026, 12, 31)))

    def test_no_visit_day_is_read_for_today(self):
        self.assertEqual(read(dental(), spans=(Span(None, date(2026, 12, 16)),), visit=None).reason, rule.COVERAGE_ENDS)
        self.assertEqual(read(dental(), spans=(Span(None, TODAY),), visit=None).outcome, Outcome.COVERED)


class ReadingRejectionsTests(unittest.TestCase):
    def test_a_rejection_is_read_before_any_coverage_line(self):
        answer = InsurerAnswer(rejections=(Rejection("75", AT_SUBSCRIBER),), lines=(dental(),))
        self.assertEqual(rule.read(answer, visit_on=VISIT, today=TODAY).outcome, Outcome.TO_FIX)

    def test_the_insurer_not_answering_is_asked_again_never_shown_as_the_patients_problem(self):
        for code, follow_up in (("42", "R"), ("42", ""), ("42", "Y"), ("80", "P"), ("80", "")):
            with self.subTest(code=code, follow_up=follow_up):
                found = rejected(Rejection(code, AT_PAYER, follow_up))
                self.assertEqual((found.outcome, found.reason, found.retry),
                                 (Outcome.NO_ANSWER, rule.INSURER_NOT_ANSWERING, True))
                self.assertIsNone(found.fixed_by)

    def test_not_answering_wins_over_anything_sent_with_it(self):
        found = rejected(Rejection("79", AT_PAYER), Rejection("42", AT_PAYER, "R"), Rejection("75", AT_SUBSCRIBER))
        self.assertEqual((found.outcome, found.retry), (Outcome.NO_ANSWER, True))

    def test_unable_to_respond_with_a_do_not_resubmit_follow_up_is_not_asked_again(self):
        for follow_up in ("C", "N", "S"):
            with self.subTest(follow_up=follow_up):
                found = rejected(Rejection("42", AT_PAYER, follow_up))
                self.assertEqual((found.outcome, found.reason, found.retry),
                                 (Outcome.NOT_CHECKED, rule.REQUEST_PROBLEM, False))

    def test_member_details_are_for_the_front_desk(self):
        cases = {"72": rule.MEMBER_ID, "73": rule.NAME, "65": rule.NAME, "71": rule.BIRTH_DATE, "60": rule.BIRTH_DATE,
                 "58": rule.BIRTH_DATE_MISSING, "75": rule.MEMBER_NOT_FOUND, "76": rule.DUPLICATE_MEMBER,
                 "68": rule.DUPLICATE_MEMBER, "67": rule.PATIENT_NOT_ON_PLAN, "77": rule.PATIENT_NOT_ON_PLAN,
                 "78": rule.NOT_ON_PLAN, "15": rule.DETAILS_MISSING, "33": rule.DETAILS_MISSING, "64": rule.DETAILS_MISSING}
        for code, reason in cases.items():
            with self.subTest(code=code):
                found = rejected(Rejection(code, AT_SUBSCRIBER, "C"))
                self.assertEqual((found.outcome, found.reason, found.retry), (Outcome.TO_FIX, reason, False))
                self.assertEqual(found.fixed_by, rule.FRONT_DESK)
                self.assertIn(reason, rule.REASONS)

    def test_of_several_member_rejections_the_soonest_to_act_on_is_shown(self):
        self.assertEqual(rejected(Rejection("73", AT_SUBSCRIBER), Rejection("72", AT_SUBSCRIBER)).reason, rule.MEMBER_ID)
        self.assertEqual(rejected(Rejection("71", AT_SUBSCRIBER), Rejection("75", AT_SUBSCRIBER)).reason,
                         rule.MEMBER_NOT_FOUND)
        self.assertEqual(rejected(Rejection("43", AT_PROVIDER), Rejection("71", AT_SUBSCRIBER)).reason, rule.BIRTH_DATE)

    def test_a_rejection_about_the_policyholder_says_so_when_the_patient_is_on_their_plan(self):
        holder = rejected(Rejection("71", AT_SUBSCRIBER), for_dependent=True)
        self.assertEqual((holder.reason, holder.whose), (rule.BIRTH_DATE, rule.POLICYHOLDER))
        patient = rejected(Rejection("71", AT_DEPENDENT), for_dependent=True)
        self.assertEqual((patient.reason, patient.whose), (rule.BIRTH_DATE, rule.PATIENT))
        # The patient is the policyholder: a rejection at the subscriber's level is about the patient.
        self.assertEqual(rejected(Rejection("71", AT_SUBSCRIBER)).whose, rule.PATIENT)

    def test_a_rejection_about_the_clinic_is_for_its_admin(self):
        for code in ("41", "43", "44", "45", "46", "47", "48", "50", "51", "52", "53", "97"):
            with self.subTest(code=code):
                found = rejected(Rejection(code, AT_PROVIDER, "C"))
                self.assertEqual((found.outcome, found.reason, found.fixed_by),
                                 (Outcome.TO_FIX, rule.CLINIC_NOT_RECOGNISED, rule.ADMIN))

    def test_missing_details_about_the_clinic_are_fumisyncs_not_the_front_desks(self):
        found = rejected(Rejection("15", AT_PROVIDER, "C"))
        self.assertEqual((found.outcome, found.reason), (Outcome.NOT_CHECKED, rule.REQUEST_PROBLEM))

    def test_what_the_insurer_only_settles_by_phone_says_to_call(self):
        for code in ("35", "49", "61", "98", "AO", "E8"):
            with self.subTest(code=code):
                found = rejected(Rejection(code, AT_SUBSCRIBER, "N"))
                self.assertEqual((found.outcome, found.reason), (Outcome.TO_FIX, rule.CALL_INSURER))

    def test_an_insurer_that_cannot_be_reached_is_fumisyncs_to_fix_and_not_asked_again(self):
        for code in ("79", "T4"):
            with self.subTest(code=code):
                found = rejected(Rejection(code, AT_PAYER, "C"))
                self.assertEqual((found.outcome, found.reason, found.retry),
                                 (Outcome.NOT_CHECKED, rule.INSURER_UNREACHABLE, False))
                self.assertIsNone(found.fixed_by)

    def test_a_code_fumisync_does_not_know_is_never_read_as_not_covered(self):
        for code in ("62", "63", "74", "ZZ", ""):
            with self.subTest(code=code):
                found = rejected(Rejection(code, AT_SUBSCRIBER))
                self.assertEqual((found.outcome, found.reason, found.retry),
                                 (Outcome.NOT_CHECKED, rule.REQUEST_PROBLEM, False))


class PlainWordsTests(unittest.TestCase):
    def said(self, finding, *, insurer="Cigna", system="Dentrix", visit=VISIT, today=TODAY):
        return rule.words(finding, insurer=insurer, system=system, visit_on=visit, today=today)

    def every_finding(self):
        for reason in sorted(rule.REASONS):
            for whose in (rule.PATIENT, rule.POLICYHOLDER):
                yield Finding(Outcome.TO_FIX, reason, whose=whose, starts=date(2027, 1, 1), ends=date(2026, 11, 30))

    def test_every_reason_has_a_headline_and_a_detail(self):
        for finding in self.every_finding():
            with self.subTest(reason=finding.reason, whose=finding.whose):
                said = self.said(finding)
                self.assertTrue(said.headline.strip() and said.detail.strip())
                self.assertTrue(said.headline[0].isupper(), said.headline)
                self.assertFalse(said.headline.endswith("."), said.headline)

    def test_the_words_never_guess_who_the_patient_is(self):
        guessed = re.compile(r"\b(he|she|him|her|hers|his|himself|herself|mr|mrs|ms)\b", re.IGNORECASE)
        for finding in self.every_finding():
            said = self.said(finding)
            for text in (said.headline, said.detail, *said.steps):
                with self.subTest(reason=finding.reason, text=text):
                    self.assertIsNone(guessed.search(text))

    def test_the_words_name_the_clinics_own_dental_system_and_no_other(self):
        named = re.compile(r"open\s?dental|dentrix|eaglesoft|nexhealth|stedi", re.IGNORECASE)
        for finding in self.every_finding():
            said = self.said(finding, system="Chairside Pro", insurer="Acme Dental")
            for text in (said.headline, said.detail, *said.steps):
                with self.subTest(reason=finding.reason, text=text):
                    self.assertIsNone(named.search(text))
        fix = self.said(Finding(Outcome.TO_FIX, rule.MEMBER_ID), system="Chairside Pro", insurer="Acme Dental")
        self.assertIn("Acme Dental", fix.headline)
        self.assertTrue(any("Chairside Pro" in step for step in fix.steps))

    def test_names_that_are_not_known_still_read_as_sentences(self):
        said = self.said(Finding(Outcome.TO_FIX, rule.MEMBER_NOT_FOUND), insurer=" ", system="")
        self.assertEqual(said.headline, "The insurer can't find this member")
        self.assertIn("your dental system", said.detail)

    def test_what_the_front_desk_can_fix_ends_with_check_again(self):
        fixable = (rule.MEMBER_NOT_FOUND, rule.MEMBER_ID, rule.NAME, rule.BIRTH_DATE, rule.BIRTH_DATE_MISSING,
                   rule.DUPLICATE_MEMBER, rule.PATIENT_NOT_ON_PLAN, rule.NOT_ON_PLAN, rule.DETAILS_MISSING,
                   rule.INACTIVE_PLAN, rule.DENTAL_NOT_COVERED, rule.NPI_MISSING, rule.CLINIC_NOT_RECOGNISED)
        for reason in fixable:
            with self.subTest(reason=reason):
                self.assertEqual(self.said(Finding(Outcome.TO_FIX, reason)).steps[-1], "Press Check again.")

    def test_coverage_dates_are_written_out(self):
        ends = self.said(Finding(Outcome.NOT_COVERED, rule.COVERAGE_ENDS, ends=date(2026, 12, 17)))
        self.assertEqual(ends.headline, "Coverage ends on Dec 17, 2026, before the visit")
        self.assertIn("The visit is on Dec 18, 2026.", ends.detail)
        ended = self.said(Finding(Outcome.NOT_COVERED, rule.COVERAGE_ENDS, ends=date(2026, 11, 30)))
        self.assertEqual(ended.headline, "Coverage ended on Nov 30, 2026")
        later = self.said(Finding(Outcome.NOT_COVERED, rule.STARTS_LATER, starts=date(2027, 1, 1)))
        self.assertEqual(later.headline, "Coverage starts on Jan 1, 2027, after the visit")
        covered = self.said(Finding(Outcome.COVERED, rule.COVERED, ends=date(2026, 12, 31)))
        self.assertEqual((covered.headline, covered.steps), ("Covered", ()))
        self.assertIn("It runs until Dec 31, 2026.", covered.detail)
        self.assertNotIn("until", self.said(Finding(Outcome.COVERED, rule.COVERED)).detail)

    def test_a_rejection_about_the_policyholder_is_worded_as_theirs(self):
        holder = self.said(Finding(Outcome.TO_FIX, rule.BIRTH_DATE, whose=rule.POLICYHOLDER))
        self.assertEqual(holder.headline, "The policyholder's date of birth doesn't match")
        self.assertIn("held by someone else", holder.detail)
        self.assertEqual(self.said(Finding(Outcome.TO_FIX, rule.BIRTH_DATE)).headline, "The date of birth doesn't match")
        missing = self.said(Finding(Outcome.TO_FIX, rule.BIRTH_DATE_MISSING, whose=rule.POLICYHOLDER))
        self.assertEqual(missing.headline, "The policyholder's date of birth is missing")

    def test_nothing_the_clinic_can_fix_is_worded_as_the_clinics_problem(self):
        for reason in (rule.INSURER_NOT_ANSWERING, rule.CHECK_DELAYED):
            with self.subTest(reason=reason):
                waiting = self.said(Finding(Outcome.NO_ANSWER, reason, retry=True))
                self.assertEqual((waiting.detail, waiting.steps), ("FumiSync keeps trying. Nothing needs fixing.", ()))
        for reason in (rule.INSURER_UNREACHABLE, rule.INSURER_UNKNOWN, rule.NOT_CONNECTED, rule.REQUEST_PROBLEM):
            with self.subTest(reason=reason):
                ours = self.said(Finding(Outcome.NOT_CHECKED, reason))
                self.assertEqual(ours.headline, "FumiSync couldn't check this one")
                self.assertIn("not with the patient's details", ours.detail)
                self.assertFalse(any("Check again" in step for step in ours.steps))

    def test_a_reason_without_its_date_still_reads(self):
        # A date the insurer should have sent and did not: the general words, not a crash.
        for reason in (rule.COVERAGE_ENDS, rule.STARTS_LATER):
            with self.subTest(reason=reason):
                self.assertTrue(self.said(Finding(Outcome.NOT_COVERED, reason)).headline)
                self.assertTrue(self.typed(Finding(Outcome.NOT_COVERED, reason)).headline)

    # A Quick check typed from an insurance card: the person is not in the dental system.

    def typed(self, finding, *, own_plan=True, insurer="Cigna", system="Dentrix"):
        return rule.words(finding, insurer=insurer, system=system, visit_on=None, today=TODAY, typed=True,
                          own_plan=own_plan)

    def test_what_was_typed_from_a_card_is_never_to_be_fixed_in_the_dental_system(self):
        for finding in self.every_finding():
            if finding.reason == rule.INSURER_NOT_MATCHED:
                continue   # never a typed check's: its insurer is chosen from the clearinghouse's own list
            said = self.typed(finding, system="Chairside Pro")
            self.assertTrue(said.headline.strip() and said.detail.strip())
            for text in (said.headline, said.detail, *said.steps):
                with self.subTest(reason=finding.reason, whose=finding.whose, text=text):
                    self.assertNotIn("Chairside Pro", text)
                    self.assertNotIn("Press Check again", text)   # a button of a visit's card
                    self.assertNotIn("visit", text)                # a Quick check has none

    def test_what_was_typed_is_what_to_correct(self):
        said = self.typed(Finding(Outcome.TO_FIX, rule.MEMBER_NOT_FOUND))
        self.assertEqual((said.headline, said.detail),
                         ("Cigna can't find this member",
                          "The member ID, name or date of birth typed doesn't match Cigna's records."))
        self.assertEqual(said.steps[-1], "Correct what differs, and check again.")
        for reason, last in ((rule.MEMBER_ID, "Correct it, and check again."), (rule.NAME, "Correct it, and check again."),
                             (rule.BIRTH_DATE, "Correct it if it differs, and check again."),
                             (rule.DUPLICATE_MEMBER, "Correct it if it differs, and check again."),
                             (rule.NOT_ON_PLAN, "Correct it if it differs, and check again."),
                             (rule.INACTIVE_PLAN, "Check again with the new card."),
                             (rule.DENTAL_NOT_COVERED, "Check again with that card."),
                             (rule.NPI_MISSING, "Check again."), (rule.CLINIC_NOT_RECOGNISED, "Check again.")):
            with self.subTest(reason=reason):
                self.assertEqual(self.typed(Finding(Outcome.TO_FIX, reason)).steps[-1], last)
        ended = self.typed(Finding(Outcome.NOT_COVERED, rule.COVERAGE_ENDS, ends=date(2026, 11, 30)))
        self.assertEqual((ended.headline, ended.steps[-1]),
                         ("Coverage ended on Nov 30, 2026", "Check again with the new card if there is one."))

    def test_a_card_typed_as_the_patients_own_is_told_someone_else_may_hold_the_plan(self):
        own = self.typed(Finding(Outcome.TO_FIX, rule.MEMBER_NOT_FOUND))
        self.assertEqual(len(own.steps), 3)
        self.assertIn("choose Someone else", own.steps[1])
        other = self.typed(Finding(Outcome.TO_FIX, rule.MEMBER_NOT_FOUND), own_plan=False)   # they already did
        self.assertEqual(other.steps, (own.steps[0], own.steps[2]))

    def test_the_policyholder_of_a_typed_card_is_still_worded_as_theirs(self):
        holder = self.typed(Finding(Outcome.TO_FIX, rule.BIRTH_DATE, whose=rule.POLICYHOLDER), own_plan=False)
        self.assertEqual((holder.headline, holder.detail),
                         ("The policyholder's date of birth doesn't match",
                          "The plan is held by someone else. Their date of birth as typed differs from Cigna's records."))
        self.assertEqual(self.typed(Finding(Outcome.TO_FIX, rule.NAME, whose=rule.POLICYHOLDER)).headline,
                         "The policyholder's name doesn't match the card")
        self.assertEqual(self.typed(Finding(Outcome.TO_FIX, rule.NAME)).headline, "The name doesn't match the card")

    def test_what_the_card_cannot_change_reads_the_same_typed_or_on_file(self):
        for finding in (Finding(Outcome.COVERED, rule.COVERED, ends=date(2026, 12, 31)),
                        Finding(Outcome.NO_ANSWER, rule.INSURER_NOT_ANSWERING, retry=True),
                        Finding(Outcome.TO_FIX, rule.CALL_INSURER), Finding(Outcome.UNSURE, rule.NOT_SAID),
                        Finding(Outcome.NOT_CHECKED, rule.REQUEST_PROBLEM)):
            with self.subTest(reason=finding.reason):
                self.assertEqual(self.typed(finding), self.said(finding, visit=None))

    def test_a_quick_check_of_someone_on_file_has_no_visit_to_speak_of(self):
        later = self.said(Finding(Outcome.NOT_COVERED, rule.STARTS_LATER, starts=date(2027, 1, 1)), visit=None)
        self.assertEqual((later.headline, later.detail),
                         ("Coverage starts on Jan 1, 2027",
                          "Cigna shows this plan starting on Jan 1, 2027. It is not active today."))
        self.assertFalse(any("visit" in step for step in later.steps))
        self.assertEqual(later.steps[-2:], ("Add that plan in Dentrix if there is one.", "Press Check again."))
        typed = self.typed(Finding(Outcome.NOT_COVERED, rule.STARTS_LATER, starts=date(2027, 1, 1)))
        self.assertEqual((typed.headline, typed.detail), (later.headline, later.detail))
        self.assertEqual(typed.steps[-1], "Check again with that plan's card if there is one.")
        checking = Finding(Outcome.UNSURE, rule.INSURER_CHECKING)
        self.assertEqual(self.typed(checking).steps, ("Call Cigna, or check again later.",))
        self.assertIn("if the visit is soon", self.said(checking).steps[0])


if __name__ == "__main__":
    unittest.main()
