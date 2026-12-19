"""The Eligibility page (eligibility, step 5): services.eligibility.page and its routes
(controllers.workspaces.eligibility).

- The page: the strip of days, the day's visits and where each one's check stands, the visits to
  fix first, the newest Quick checks. Every time on it is the clinic's own.
- What a person asks for from it: Check, Check again, Paying themselves, Check all.
- Quick check: someone in the dental system (found there, named from there), or someone new typed
  from their card (the insurer found again in the clearinghouse's list).
- Every check, in pages.
- The routes: the clinic's whole team, and nobody else.

SQLite, a fake dental system, a fake insurer list and a fake insurer. No request leaves this
machine. December 2026: the 17th is a Thursday, the 18th a Friday, the 21st a Monday.
"""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update

from app.controllers.workspaces import eligibility as routes
from app.domain import eligibility as rule
from app.domain import insurers as insurer_rule
from app.domain.eligibility import Person
from app.domain.errors import IncompleteAnswer, ProviderUnavailable
from app.domain.insurers import Payer
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.practice.ports import PracticePatient
from app.models.entities import EligibilityCheck, Patients, RegisteredClinics, UserNotification, Users
from app.schemas.api import (
    eligibility_card_person_in, eligibility_day_checked_out, eligibility_history_out, eligibility_page_out,
    eligibility_people_out, eligibility_quick_check_in, eligibility_quick_check_out, eligibility_to_fix_out,
    eligibility_visit_out,
)
from app.security.encryption import encrypt_secret
from app.services.eligibility import checking, checks, notices, page
from app.services.errors import Conflict, InvalidRequest, NotFound, OperationFailed
from test_eligibility_checks import FRIDAY, MEMBER_NOT_FOUND, MONDAY, NOT_ANSWERING, NOW, THURSDAY, active, at, ident
from test_eligibility_insurance import DELTA_CA, coverage, person
from test_eligibility_settings import TUESDAY, WithATeam

WEDNESDAY_BEFORE, SATURDAY, WEDNESDAY, NEXT_THURSDAY = (
    date(2026, 12, 16), date(2026, 12, 19), date(2026, 12, 23), date(2026, 12, 24))
SMILE_CO = Payer("ENROL", "55555", "Smile Co", checks=insurer_rule.CHECKS_NEED_ENROLMENT)
JORDAN = Person("Jordan", "Miles", date(1988, 4, 12))
SYSTEM = "OpenDental"   # the clinic's dental system, by the name its team knows it


class WithThePage(WithATeam):
    """Sunrise, with eligibility on and its team. Patient 13, Elephant Dent, has a dental plan."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.names = {13: ("Elephant", "Dent")}
        self.list.answers["77777"] = [DELTA_CA]
        self.unsaved_when_rung: list[bool] = []   # whether anything was still unsaved as the worker was rung
        self.rung.side_effect = lambda: self.unsaved_when_rung.append(self.db.in_transaction())
        for active_patch in (patch.object(page, "practice_system_for", lambda clinic: self.system),
                             patch.object(checking, "eligibility_source", lambda: self.insurer),
                             patch.object(page, "_now", lambda: NOW),
                             patch.object(checks, "_now", lambda: NOW)):
            active_patch.start()
            self.addCleanup(active_patch.stop)

    def patient(self, pat_num: int, first: str, last: str, *, plan: bool = True) -> int:
        """Someone in the dental system, with a dental plan of their own unless said."""
        self.system.people[pat_num] = person(pat_num, first, last)
        self.system.plans[pat_num] = [coverage(coverage_id=100 + pat_num, policyholder_id=pat_num)] if plan else []
        self.names[pat_num] = (first, last)
        return pat_num

    async def visit(self, day, clock="09:00", *, pat_num=13, **more):
        """A booked visit; the patient's name is kept as FumiSync keeps it, encrypted."""
        made = await super().visit(day, clock, pat_num=pat_num, **more)
        first, last = self.names.get(pat_num, ("Elephant", "Dent"))
        await self.db.execute(update(Patients).where(Patients.id == made.pat_id)
                              .values(FName=encrypt_secret(first), LName=encrypt_secret(last)))
        await self.db.commit()
        return made

    async def give_to(self, visit, pat_num: int) -> None:
        """The visit goes to another patient, whose name is kept as FumiSync keeps it."""
        await super().give_to(visit, pat_num)
        first, last = self.names.get(pat_num, ("Second", "Example"))
        await self.db.execute(update(Patients).where(Patients.id == self.patient_of(visit))
                              .values(FName=encrypt_secret(first), LName=encrypt_secret(last)))
        await self.db.commit()

    async def result(self, visit, day: date, outcome: str, reason: str | None = None, *, moment: datetime = NOW,
                     **fields) -> EligibilityCheck:
        """A visit's finished check, written by hand."""
        row = EligibilityCheck(**{
            "id": uuid4(), "clinic_id": self.clinic_id, "kind": checks.VISIT, "appointment_id": ident(visit),
            "patient_id": self.patient_of(visit), "visit_on": day, "state": checks.DONE, "outcome": outcome,
            "reason": reason, "checked_at": moment, "created_at": moment, "insurer_name": "Metlife Dental",
            "holder": "self", **fields})
        self.db.add(row)
        await self.db.commit()
        return row

    async def to_fix(self, visit, day: date, **fields) -> EligibilityCheck:
        return await self.result(visit, day, "to_fix", rule.MEMBER_NOT_FOUND, **fields)

    async def checked(self, visit, *answers) -> str | None:
        """A person's check of the visit, run: the insurer answers as scripted."""
        self.insurer.script = list(answers)
        return await self.run_check(await self.asked_check(visit))

    async def the_clinic(self) -> RegisteredClinics:
        return await self.db.get(RegisteredClinics, self.clinic_id, populate_existing=True)

    async def the_page(self, **asked) -> eligibility_page_out:
        return eligibility_page_out(**await page.page(self.db, await self.the_clinic(), **{"now": NOW, **asked}))

    async def card(self, visit) -> eligibility_visit_out:
        return eligibility_visit_out(**await page.visit(self.db, await self.the_clinic(), ident(visit), now=NOW))

    async def all_checks(self) -> list[EligibilityCheck]:
        return list((await self.db.scalars(select(EligibilityCheck).order_by(EligibilityCheck.created_at)
                                           .execution_options(populate_existing=True))).all())


# ------------------------------------------------------------------ the page

class ThePageTests(WithThePage):
    async def test_a_clinic_that_never_switched_on_gets_the_frame_and_nothing_in_it(self):
        await self.visit(FRIDAY)
        await self.never_switched_on()
        shown = await self.the_page()
        self.assertEqual((shown.enabled, shown.available, shown.dental_system), (False, True, SYSTEM))
        self.assertEqual((shown.days, shown.visits, shown.to_fix, shown.recent, shown.to_fix_total), ([], [], [], [], 0))
        self.assertEqual((shown.today, shown.now, shown.day), (THURSDAY, "2026-12-17T15:00", THURSDAY))
        # What a clinic starts with, for the words on the switch-on card.
        self.assertEqual((shown.automatic, shown.check_hour, shown.can_go_back), (True, 7, False))

    async def test_a_dental_system_insurance_cannot_be_read_from_gets_nothing_and_says_so(self):
        await self.visit(FRIDAY)
        with patch.object(page, "reads_insurance", lambda provider: False):
            shown = await self.the_page()
        self.assertEqual((shown.available, shown.enabled, shown.days, shown.visits), (False, False, [], []))

    async def test_a_clinic_that_switched_off_gets_nothing_either(self):
        await self.visit(FRIDAY)
        self.settings.enabled = False
        await self.db.commit()
        shown = await self.the_page()
        self.assertEqual((shown.enabled, shown.days, shown.visits), (False, [], []))

    async def test_the_strip_is_the_next_six_working_days(self):
        shown = await self.the_page()
        self.assertEqual([cell.day for cell in shown.days],
                         [THURSDAY, FRIDAY, MONDAY, TUESDAY, WEDNESDAY, NEXT_THURSDAY])
        self.assertEqual((shown.enabled, shown.automatic, shown.check_hour, shown.can_go_back), (True, True, 7, False))

    async def test_a_weekend_day_is_on_the_strip_only_when_the_clinic_has_visits_on_it(self):
        await self.visit(SATURDAY)
        shown = await self.the_page()
        self.assertEqual([cell.day for cell in shown.days], [THURSDAY, FRIDAY, SATURDAY, MONDAY, TUESDAY, WEDNESDAY])
        self.assertEqual([cell.visits for cell in shown.days], [0, 0, 1, 0, 0, 0])

    async def test_the_day_listed_is_the_next_one_after_today_unless_one_is_asked_for(self):
        today, tomorrow, later = await self.visit(THURSDAY, "16:00"), await self.visit(FRIDAY), await self.visit(TUESDAY)
        shown = await self.the_page()
        self.assertEqual((shown.day, [card.appointment_id for card in shown.visits]), (FRIDAY, [ident(tomorrow)]))
        shown = await self.the_page(day=THURSDAY)
        self.assertEqual((shown.day, [card.appointment_id for card in shown.visits]), (THURSDAY, [ident(today)]))
        shown = await self.the_page(day=TUESDAY)
        self.assertEqual((shown.day, [card.appointment_id for card in shown.visits]), (TUESDAY, [ident(later)]))

    async def test_a_day_past_the_strip_is_still_read(self):
        far = date(2027, 3, 1)
        visit = await self.visit(far)
        shown = await self.the_page(day=far)
        self.assertEqual([card.appointment_id for card in shown.visits], [ident(visit)])

    async def test_a_day_already_past_lists_its_visits_and_asks_nobody_to_fix_them(self):
        visit = await self.visit(WEDNESDAY_BEFORE)
        await self.to_fix(visit, WEDNESDAY_BEFORE)
        shown = await self.the_page(day=WEDNESDAY_BEFORE)
        self.assertEqual(([(card.appointment_id, card.status) for card in shown.visits], shown.to_fix, shown.to_fix_total),
                         ([(ident(visit), "fix")], [], 0))

    async def test_the_strip_starts_where_asked_and_never_before_today(self):
        shown = await self.the_page(start=MONDAY)
        self.assertEqual(([cell.day for cell in shown.days][:2], shown.can_go_back, shown.day),
                         ([MONDAY, TUESDAY], True, MONDAY))
        shown = await self.the_page(start=date(2026, 12, 1))
        self.assertEqual((shown.days[0].day, shown.can_go_back, shown.day), (THURSDAY, False, FRIDAY))

    async def test_the_days_visits_come_in_the_order_they_start(self):
        late, early, noon = await self.visit(FRIDAY, "15:30"), await self.visit(FRIDAY, "08:00"), await self.visit(FRIDAY, "12:00")
        shown = await self.the_page()
        self.assertEqual([card.appointment_id for card in shown.visits], [ident(early), ident(noon), ident(late)])
        self.assertEqual([card.starts_at for card in shown.visits],
                         ["2026-12-18T08:00", "2026-12-18T12:00", "2026-12-18T15:30"])

    async def test_a_visit_no_longer_booked_and_another_clinics_are_not_on_the_page(self):
        await self.visit(FRIDAY, status="Broken")
        other = await self.another_clinic()
        await self.visit(FRIDAY, clinic=other)
        shown = await self.the_page()
        self.assertEqual((shown.visits, shown.days[1].visits), ([], 0))

    async def test_a_patients_name_is_read_from_what_fumisync_keeps_encrypted(self):
        self.patient(14, "Sarah", "Johnson")
        await self.visit(FRIDAY, "08:30", pat_num=14)
        unreadable = await self.visit(FRIDAY, "09:00", pat_num=15)
        await self.db.execute(update(Patients).where(Patients.id == unreadable.pat_id).values(FName="not a secret"))
        await self.db.commit()
        shown = await self.the_page()
        # A name that cannot be read is left out, never shown garbled.
        self.assertEqual([card.patient_name for card in shown.visits], ["Sarah Johnson", "Dent"])
        await self.db.execute(update(Patients).where(Patients.id == unreadable.pat_id).values(LName=None))
        await self.db.commit()
        self.assertEqual([card.patient_name for card in (await self.the_page()).visits], ["Sarah Johnson", "Patient"])

    async def test_a_new_patient_is_marked(self):
        visit = await self.visit(FRIDAY)
        self.assertFalse((await self.the_page()).visits[0].new_patient)
        visit.new_patient = True
        await self.db.commit()
        self.assertTrue((await self.the_page()).visits[0].new_patient)

    async def test_the_clinics_own_clock_is_the_pages(self):
        self.clinic.clinic_timezone = "America/New_York"   # 15:00 UTC is 10:00 there
        await self.db.commit()
        visit = await self.visit(FRIDAY, "08:30")
        self.assertEqual(await self.checked(visit), "done")
        shown = await self.the_page()
        self.assertEqual((shown.now, shown.today, shown.visits[0].starts_at, shown.visits[0].checked_at),
                         ("2026-12-17T10:00", THURSDAY, "2026-12-18T08:30", "2026-12-17T10:00"))
        # Late in the evening in UTC is still the clinic's same day; early in UTC is its day before.
        late = await self.the_page(now=datetime(2026, 12, 18, 3, 0, tzinfo=timezone.utc))
        self.assertEqual((late.today, late.now), (THURSDAY, "2026-12-17T22:00"))


class WhereAVisitStandsTests(WithThePage):
    async def test_no_check_yet(self):
        visit = await self.visit(MONDAY)
        card = await self.card(visit)
        self.assertEqual((card.status, card.check_id, card.headline, card.steps, card.checked_at, card.checked_by),
                         ("unchecked", None, None, [], None, None))
        # FumiSync checks it by itself on the last working day before, at the clinic's hour.
        self.assertEqual(card.check_at, "2026-12-18T07:00")

    async def test_when_fumisync_checks_by_itself_follows_the_owners_rule(self):
        soon = await self.visit(FRIDAY, booked=NOW - timedelta(hours=1))  # booked 2 days or less ahead: at booking
        self.assertEqual((await self.card(soon)).check_at, "2026-12-17T14:00")
        self.settings.check_hour = 6
        await self.db.commit()
        self.assertEqual((await self.card(await self.visit(TUESDAY))).check_at, "2026-12-21T06:00")
        self.settings.automatic = False   # by hand only: FumiSync makes none
        await self.db.commit()
        self.assertIsNone((await self.card(soon)).check_at)

    async def test_covered(self):
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.checked(visit), "done")
        card = await self.card(visit)
        self.assertEqual((card.status, card.headline, card.insurer, card.holder, card.fixed_by),
                         ("covered", "Covered", "Metlife Dental", "self", None))
        self.assertEqual((card.checked_at, card.checked_by, card.retry_at, card.check_at),
                         ("2026-12-17T15:00", "Ada", None, None))
        self.assertEqual(card.check_id, ident(await self.only_check(visit)))

    async def test_needing_a_fix_says_what_to_do_in_the_clinics_own_dental_system(self):
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.checked(visit, MEMBER_NOT_FOUND), "done")
        card = await self.card(visit)
        self.assertEqual((card.status, card.headline, card.fixed_by),
                         ("fix", "Metlife Dental can't find this member", "front_desk"))
        self.assertIn(SYSTEM, card.detail)
        self.assertEqual(card.steps[-1], "Press Check again.")
        self.assertEqual(len(card.steps), 3)

    async def test_what_the_admin_fixes_says_so(self):
        visit = await self.visit(FRIDAY)
        await self.result(visit, FRIDAY, "to_fix", rule.INSURER_NOT_MATCHED)
        card = await self.card(visit)
        self.assertEqual((card.status, card.fixed_by, card.headline), ("fix", "admin", "This insurer needs choosing once"))

    async def test_not_covered_and_unsure_need_fixing_too(self):
        no, unsure = await self.visit(FRIDAY, "09:00"), await self.visit(FRIDAY, "10:00")
        await self.result(no, FRIDAY, "not_covered", rule.INACTIVE_PLAN)
        await self.result(unsure, FRIDAY, "unsure", rule.NOT_SAID)
        self.assertEqual([(await self.card(visit)).status for visit in (no, unsure)], ["fix", "fix"])

    async def test_an_insurer_not_answering_yet_says_when_it_is_asked_again(self):
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.checked(visit, NOT_ANSWERING), "later")
        card = await self.card(visit)
        self.assertEqual((card.status, card.retry_at, card.checked_at), ("waiting", "2026-12-17T15:01", None))
        self.assertEqual((card.headline, card.detail, card.steps),
                         ("Metlife Dental isn't answering right now", "FumiSync keeps trying. Nothing needs fixing.", []))

    async def test_an_insurer_that_never_answered_is_a_persons_to_ask_again(self):
        visit = await self.visit(FRIDAY)
        await self.result(visit, FRIDAY, "no_answer", rule.INSURER_NOT_ANSWERING)
        card = await self.card(visit)
        self.assertEqual((card.status, card.retry_at, card.checked_at), ("no_answer", None, "2026-12-17T15:00"))
        # "FumiSync keeps trying" would no longer be true.
        self.assertNotIn("keeps trying", card.detail)
        self.assertEqual(card.steps, ["Press Check again."])

    async def test_what_fumisync_could_not_ask_is_never_worded_as_the_clinics_problem(self):
        visit = await self.visit(FRIDAY)
        await self.result(visit, FRIDAY, "not_checked", rule.REQUEST_PROBLEM)
        card = await self.card(visit)
        self.assertEqual((card.status, card.headline, card.fixed_by), ("not_checked", "FumiSync couldn't check this one", None))
        unreachable = await self.visit(FRIDAY, "10:00")
        await self.result(unreachable, FRIDAY, "not_checked", rule.INSURER_UNREACHABLE)
        self.assertIn("FumiSync's side", (await self.card(unreachable)).detail)

    async def test_asked_for_and_not_answered_yet(self):
        visit = await self.visit(FRIDAY)
        await self.asked_check(visit)
        card = await self.card(visit)
        self.assertEqual((card.status, card.headline, card.checked_at, card.retry_at, card.checked_by, card.check_at),
                         ("checking", None, None, None, "Ada", None))

    async def test_no_dental_plan_on_file(self):
        visit = await self.visit(FRIDAY, pat_num=self.patient(14, "Tunde", "Bakare", plan=False))
        self.assertEqual(await self.checked(visit), "done")
        card = await self.card(visit)
        self.assertEqual((card.status, card.headline, card.insurer), ("no_insurance", "No dental insurance on file", None))
        self.assertEqual(card.steps, [f"If the patient has dental insurance, add the plan in {SYSTEM}.", "Press Check again."])

    async def test_paying_themselves(self):
        visit = await self.visit(FRIDAY)
        await checks.paying_themselves(self.db, self.clinic, ident(visit), by=self.bola.id, now=NOW)
        await self.db.commit()
        card = await self.card(visit)
        self.assertEqual((card.status, card.headline, card.checked_by, card.check_at),
                         ("self_pay", "Paying themselves", "Bola", None))

    async def test_fumisyncs_own_check_names_nobody(self):
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.run_check(await self.planned_check(visit)), "done")
        card = await self.card(visit)
        self.assertEqual((card.status, card.checked_by), ("covered", None))

    async def test_the_newest_check_decides_and_a_dropped_one_never_does(self):
        visit = await self.visit(FRIDAY)
        await self.to_fix(visit, FRIDAY, moment=NOW - timedelta(hours=2))
        self.assertEqual((await self.card(visit)).status, "fix")
        await self.result(visit, FRIDAY, "covered", rule.COVERED, moment=NOW - timedelta(hours=1),
                          asked_by=ident(self.ada))
        self.assertEqual((await self.card(visit)).status, "covered")
        dropped = EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.VISIT, appointment_id=ident(visit),
                                   patient_id=self.patient_of(visit), visit_on=FRIDAY, state=checks.DROPPED,
                                   reason=checks.VISIT_MOVED, created_at=NOW)
        self.db.add(dropped)
        await self.db.commit()
        self.assertEqual((await self.card(visit)).status, "covered")

    async def test_an_answer_taken_for_another_day_is_read_for_the_day_the_visit_is_on_now(self):
        # Covered until Friday the 18th, asked about for Thursday. The visit then moved.
        visit = await self.visit(THURSDAY, "16:00")
        await self.result(visit, THURSDAY, "covered", rule.COVERED, ends_on=FRIDAY)
        self.assertEqual((await self.card(visit)).status, "covered")
        await self.move(visit, FRIDAY)
        card = await self.card(visit)
        # Still covered, by the dates the insurer gave: the card says it was not asked again.
        self.assertEqual((card.status, card.detail),
                         ("covered", "Metlife Dental shows active dental coverage. It runs until Dec 18, 2026. This was "
                                     "checked for Dec 17, 2026, before the visit moved; the plan's dates reach the new day."))
        await self.move(visit, MONDAY)
        card = await self.card(visit)
        self.assertEqual((card.status, card.headline), ("fix", "Coverage ends on Dec 18, 2026, before the visit"))
        # And what the clinic's team has to fix stays theirs to fix, whatever the day.
        other = await self.visit(THURSDAY, "17:00")
        await self.to_fix(other, THURSDAY)
        await self.move(other, MONDAY)
        self.assertEqual((await self.card(other)).status, "fix")

    async def test_covered_with_no_end_date_says_nothing_of_the_day_a_visit_moved_to(self):
        # Asked about Thursday: active, and the insurer gave no end date. The visit then moved to
        # Monday: it must not look verified for a day nobody asked about (review, 2026-12-19).
        visit = await self.visit(THURSDAY, "16:00")
        await self.result(visit, THURSDAY, "covered", rule.COVERED, moment=NOW - timedelta(hours=3),
                          asked_by=ident(self.ada))
        card = await self.card(visit)
        self.assertEqual((card.status, card.detail), ("covered", "Metlife Dental shows active dental coverage."))
        await self.move(visit, MONDAY)
        card = await self.card(visit)
        self.assertEqual((card.status, card.check_id, card.check_at), ("unchecked", None, "2026-12-18T07:00"))
        self.assertEqual((card.headline, card.detail, card.steps),
                         ("Not checked for its new day yet",
                          "Metlife Dental showed active dental coverage when this visit was checked for Dec 17, 2026. "
                          "The visit has moved since, so it is checked again for its new day.", []))
        # Who found that, and when, stay on the card.
        self.assertEqual((card.insurer, card.holder, card.checked_at, card.checked_by),
                         ("Metlife Dental", "self", "2026-12-17T12:00", "Ada"))
        shown = await self.the_page(day=MONDAY)
        self.assertEqual(([cell.counts["unchecked"] for cell in shown.days if cell.day == MONDAY],
                          [(listed.status, listed.checked_by) for listed in shown.visits]), ([1], [("unchecked", "Ada")]))
        # FumiSync asks again by itself when the new day's check comes due, and the card follows.
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        self.assertEqual((await self.card(visit)).status, "checking")

    async def test_a_moved_visit_is_covered_again_only_by_a_new_question(self):
        # What the card says is what happens: "checked again for its new day" asks the insurer
        # about that day. The new check used to count Thursday's answer a second time, and the
        # card turned to covered with nobody asked about Monday (review, 2026-12-19).
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.checked(visit), "done")
        await self.move(visit, MONDAY)
        card = await self.card(visit)
        self.assertEqual((card.status, card.check_at), ("unchecked", "2026-12-18T07:00"))
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        self.assertEqual(await self.run_check((await self.checks_of(visit))[1], at(FRIDAY, 7)), "done")
        card = await self.card(visit)
        self.assertEqual((card.status, card.checked_at, card.checked_by, len(self.insurer.asked)),
                         ("covered", "2026-12-18T07:00", None, 2))

    async def test_moved_away_and_back_the_visit_stands_by_the_answer_it_had_for_that_day(self):
        # Checked for Friday, moved to Monday and checked there, then moved back to Friday. The
        # card read only the newest check (Monday's): "not checked for its new day", with a time
        # for a check that the planning, which saw Friday's check, never made (review, 2026-12-19).
        visit = await self.visit(FRIDAY)
        fridays = await self.result(visit, FRIDAY, "covered", rule.COVERED, moment=NOW - timedelta(hours=3))
        await self.move(visit, MONDAY)
        await self.result(visit, MONDAY, "covered", rule.COVERED, moment=NOW - timedelta(hours=1))
        await self.move(visit, FRIDAY)
        card = await self.card(visit)
        self.assertEqual((card.status, card.check_id, card.check_at, card.detail),
                         ("covered", ident(fridays), None, "Metlife Dental shows active dental coverage."))
        shown = await self.the_page(day=FRIDAY)
        self.assertEqual([(cell.counts["covered"], cell.counts["unchecked"], cell.checks_at)
                          for cell in shown.days if cell.day == FRIDAY], [(1, 0, None)])
        # And the planning reads it the same way: nothing is owed, by FumiSync or by "Check all".
        self.assertEqual(await self.plan(), 0)
        self.assertEqual(await page.check_day(self.db, await self.the_clinic(), FRIDAY, by=self.ada, now=NOW),
                         {"asked": 0})

    async def test_a_problem_undone_by_a_later_covered_answer_leaves_the_day_unchecked(self):
        # Friday: member not found. Corrected, moved to Monday and found covered there, then moved
        # back. The old problem is no longer known to be there, and Monday's answer says nothing
        # of Friday: unchecked, and FumiSync does make the check the card names.
        visit = await self.visit(FRIDAY)
        await self.to_fix(visit, FRIDAY, moment=NOW - timedelta(hours=3))
        await self.move(visit, MONDAY)
        await self.result(visit, MONDAY, "covered", rule.COVERED, moment=NOW - timedelta(hours=1))
        await self.move(visit, FRIDAY)
        card = await self.card(visit)
        self.assertEqual((card.status, card.check_id, card.check_at, card.headline),
                         ("unchecked", None, "2026-12-17T07:00", "Not checked for its new day yet"))
        self.assertEqual(card.detail, "Metlife Dental showed active dental coverage when this visit was checked for "
                                      "Dec 21, 2026. The visit has moved since, so it is checked again for its new day.")
        self.assertEqual((await self.the_page()).to_fix_total, 0)
        self.assertEqual(await self.plan(), 1)
        self.assertEqual((await self.card(visit)).status, "checking")

    async def test_a_clinic_that_checks_by_hand_is_told_to_press_check_for_the_new_day(self):
        # FumiSync makes no check by itself there: the card must not promise one.
        self.settings.automatic = False
        await self.db.commit()
        visit = await self.visit(THURSDAY, "16:00")
        await self.result(visit, THURSDAY, "covered", rule.COVERED, moment=NOW - timedelta(hours=3))
        await self.move(visit, MONDAY)
        card = await self.card(visit)
        self.assertEqual((card.status, card.check_at), ("unchecked", None))
        self.assertEqual(card.detail, "Metlife Dental showed active dental coverage when this visit was checked for "
                                      "Dec 17, 2026. The visit has moved since. Press Check to ask about its new day.")
        self.assertEqual([listed.detail for listed in (await self.the_page(day=MONDAY)).visits], [card.detail])
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 0)

    async def test_a_visit_given_to_another_patient_does_not_stand_by_the_first_ones_answer(self):
        # A booking that had not reached the dental system yet takes another patient
        # (appointment_service.book): the first one's "covered" is not the second's (review, 2026-12-19).
        self.patient(14, "Second", "Example")
        visit = await self.visit(FRIDAY)
        await self.result(visit, FRIDAY, "covered", rule.COVERED)
        card = await self.card(visit)
        self.assertEqual((card.status, card.patient_name), ("covered", "Elephant Dent"))
        await self.give_to(visit, 14)
        card = await self.card(visit)
        self.assertEqual((card.status, card.patient_name), ("unchecked", "Second Example"))
        self.assertEqual((card.check_id, card.insurer, card.headline, card.detail, card.checked_at),
                         (None, None, None, None, None))        # nothing of the first patient's check is shown
        self.assertEqual(card.check_at, "2026-12-17T07:00")     # theirs is due: FumiSync makes it at its next look
        shown = await self.the_page(day=FRIDAY)
        self.assertEqual([(listed.patient_name, listed.status) for listed in shown.visits], [("Second Example", "unchecked")])
        # Given back, the first patient's answer is theirs again.
        await self.give_to(visit, 13)
        self.assertEqual((await self.card(visit)).status, "covered")

    async def test_what_needed_fixing_for_the_first_patient_is_not_the_second_ones_to_fix(self):
        self.patient(14, "Second", "Example")
        visit = await self.visit(FRIDAY)
        await self.to_fix(visit, FRIDAY)
        self.assertEqual(((await self.the_page()).to_fix_total,
                          (await page.to_fix(self.db, await self.the_clinic(), now=NOW))["count"]), (1, 1))
        await self.give_to(visit, 14)
        shown = await self.the_page()
        self.assertEqual((shown.to_fix_total, shown.to_fix), (0, []))
        self.assertEqual((await page.to_fix(self.db, await self.the_clinic(), now=NOW))["count"], 0)
        # "Check all" asks for the visit's new patient: the day has someone nobody asked about.
        self.assertEqual(await page.check_day(self.db, await self.the_clinic(), FRIDAY, by=self.ada, now=NOW),
                         {"asked": 1})

    async def test_a_visit_of_another_clinic_or_none_is_not_found(self):
        other = await self.another_clinic()
        theirs = await self.visit(FRIDAY, clinic=other)
        for visit_id in (ident(theirs), uuid4()):
            with self.assertRaises(NotFound):
                await page.visit(self.db, await self.the_clinic(), visit_id, now=NOW)


class OneCardTests(WithThePage):
    async def test_a_card_promises_a_check_only_while_fumisync_checks_by_itself(self):
        visit = await self.visit(MONDAY)
        self.assertEqual((await self.card(visit)).check_at, "2026-12-18T07:00")
        self.settings.enabled = False   # switched off: nothing is checked, so no time is promised
        await self.db.commit()
        shown = await self.card(visit)
        self.assertEqual((shown.status, shown.check_at), ("unchecked", None))


class TheDaysTests(WithThePage):
    async def test_each_day_counts_its_visits_by_where_they_stand(self):
        covered, fix, waiting, checking, none, unchecked = [
            await self.visit(FRIDAY, f"{hour:02d}:00", pat_num=self.patient(20 + hour, "Pat", f"Number{hour}"))
            for hour in range(8, 14)]
        self.system.plans[20 + 12] = []
        self.assertEqual(await self.checked(covered), "done")
        self.assertEqual(await self.checked(fix, MEMBER_NOT_FOUND), "done")
        self.assertEqual(await self.checked(waiting, NOT_ANSWERING), "later")
        self.assertEqual(await self.checked(none), "done")
        await self.asked_check(checking)
        shown = await self.the_page()
        friday = shown.days[1]
        self.assertEqual((friday.day, friday.visits), (FRIDAY, 6))
        self.assertEqual(friday.counts, {"covered": 1, "fix": 1, "waiting": 1, "no_answer": 0, "not_checked": 0,
                                         "checking": 1, "no_insurance": 1, "self_pay": 0, "unchecked": 1})
        self.assertEqual([card.status for card in shown.visits],
                         ["covered", "fix", "waiting", "checking", "no_insurance", "unchecked"])
        self.assertEqual(ident(unchecked), shown.visits[-1].appointment_id)
        # A day with nothing booked still shows, with nothing counted.
        self.assertEqual((shown.days[2].visits, set(shown.days[2].counts.values())), (0, {0}))

    async def test_a_day_says_when_fumisync_checks_it_while_that_is_to_come(self):
        await self.visit(FRIDAY)    # its morning was today's: already past
        await self.visit(MONDAY)    # checked on Friday morning
        await self.visit(TUESDAY)   # checked on Monday morning
        shown = await self.the_page()
        self.assertEqual([cell.checks_at for cell in shown.days],
                         [None, None, "2026-12-18T07:00", "2026-12-21T07:00", None, None])

    async def test_a_day_with_nothing_left_to_check_or_a_clinic_checking_by_hand_says_no_time(self):
        visit = await self.visit(MONDAY)
        await self.result(visit, MONDAY, "covered", rule.COVERED)
        self.assertIsNone((await self.the_page()).days[2].checks_at)
        await self.visit(MONDAY, "10:00")
        self.assertEqual((await self.the_page()).days[2].checks_at, "2026-12-18T07:00")
        self.settings.automatic = False
        await self.db.commit()
        shown = await self.the_page()
        self.assertEqual((shown.automatic, shown.days[2].checks_at), (False, None))

    async def test_the_hour_is_the_one_the_clinic_chose(self):
        await self.visit(MONDAY)
        self.settings.check_hour = 8
        await self.db.commit()
        shown = await self.the_page()
        self.assertEqual((shown.check_hour, shown.days[2].checks_at), (8, "2026-12-18T08:00"))


class VisitsToFixTests(WithThePage):
    async def count(self) -> int:
        """The count beside the page's name in the menu."""
        return eligibility_to_fix_out(**await page.to_fix(self.db, await self.the_clinic(), now=NOW)).count

    async def test_the_count_in_the_menu_is_of_the_same_visits(self):
        self.assertEqual(await self.count(), 0)
        await self.to_fix(await self.visit(FRIDAY, "08:00"), FRIDAY)
        await self.to_fix(await self.visit(MONDAY), MONDAY)
        await self.result(await self.visit(FRIDAY, "10:00"), FRIDAY, "covered", rule.COVERED)
        await self.visit(FRIDAY, "11:00")                                            # no check yet
        await self.to_fix(await self.visit(WEDNESDAY_BEFORE), WEDNESDAY_BEFORE)      # yesterday's
        beyond = THURSDAY + page.FIX_AHEAD + timedelta(days=1)
        await self.to_fix(await self.visit(beyond), beyond)                          # further than the page reads
        self.assertEqual((await self.count(), (await self.the_page()).to_fix_total), (2, 2))
        with patch.object(page, "FIX_LIMIT", 1):   # what the page leaves out of its list is still counted
            self.assertEqual(await self.count(), 2)

    async def test_the_page_the_count_the_morning_email_and_the_bell_read_a_moved_visit_alike(self):
        # One rule reads a visit for all of them (domain.check_standing). Six visits on Friday,
        # each with what it was found to be on the days it has been on.
        long_ago, lately = NOW - timedelta(hours=3), NOW - timedelta(hours=1)
        visits = {}
        for number, name in enumerate(("found wrong while away", "undone while away", "nobody heard while away",
                                       "ends before", "no date", "dates reach")):
            visits[name] = await self.visit(FRIDAY, f"{9 + number}:00")
        await self.result(visits["found wrong while away"], FRIDAY, "covered", rule.COVERED, moment=long_ago)
        await self.to_fix(visits["found wrong while away"], MONDAY, moment=lately)
        await self.to_fix(visits["undone while away"], FRIDAY, moment=long_ago)
        await self.result(visits["undone while away"], MONDAY, "covered", rule.COVERED, moment=lately)
        await self.to_fix(visits["nobody heard while away"], FRIDAY, moment=long_ago)
        await self.result(visits["nobody heard while away"], MONDAY, "no_answer", rule.INSURER_UNREACHABLE, moment=lately)
        await self.result(visits["ends before"], THURSDAY, "covered", rule.COVERED, ends_on=THURSDAY)
        await self.result(visits["no date"], THURSDAY, "covered", rule.COVERED)
        await self.result(visits["dates reach"], THURSDAY, "covered", rule.COVERED, ends_on=date(2026, 12, 31))
        self.db.add_all([UserNotification(id=uuid4(), user_id=ident(self.chi), kind=notices.KIND, clinic_id=self.clinic_id,
                                          message=name, subject_key=str(ident(visit))) for name, visit in visits.items()])
        await self.db.commit()
        shown = await self.the_page(day=FRIDAY)
        names = {ident(visit): name for name, visit in visits.items()}
        self.assertEqual({names[card.appointment_id]: card.status for card in shown.visits},
                         {"found wrong while away": "fix", "undone while away": "unchecked",
                          "nobody heard while away": "fix", "ends before": "fix", "no date": "unchecked",
                          "dates reach": "covered"})
        to_fix = {"found wrong while away", "nobody heard while away", "ends before"}
        self.assertEqual(({names[card.appointment_id] for card in shown.to_fix}, shown.to_fix_total, await self.count()),
                         (to_fix, 3, 3))
        self.assertEqual(await notices.needing_a_fix(self.db, self.clinic_id, datetime(2026, 12, 17, 15, 0)), {FRIDAY: 3})
        self.assertEqual(await notices.clear_stale(self.db, now=NOW), 3)
        left = await self.db.scalars(select(UserNotification.message).where(UserNotification.kind == notices.KIND))
        self.assertEqual(set(left.all()), to_fix)
        # And FumiSync plans its own check for the two the page shows as unchecked, and for the
        # one whose day no check was ever asked about (its plan ended, by the insurer's date).
        self.assertEqual(await self.plan(), 3)
        planned = [check for check in await self.all_checks() if check.state == checks.DUE]
        self.assertEqual({names[check.appointment_id] for check in planned}, {"undone while away", "ends before", "no date"})

    async def test_the_count_is_only_this_clinics_and_nothing_while_eligibility_is_off(self):
        other = await self.another_clinic()
        theirs = await self.visit(FRIDAY, clinic=other)
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=other.id, kind=checks.VISIT, appointment_id=ident(theirs),
                                     patient_id=self.patient_of(theirs), visit_on=FRIDAY, state=checks.DONE,
                                     outcome="to_fix", reason=rule.MEMBER_ID, checked_at=NOW, created_at=NOW))
        await self.db.commit()
        self.assertEqual(await self.count(), 0)
        self.assertEqual(await page.to_fix(self.db, other, now=NOW), {"count": 1})   # theirs to see, not ours
        await self.to_fix(await self.visit(FRIDAY), FRIDAY)
        self.assertEqual(await self.count(), 1)
        self.settings.enabled = False
        await self.db.commit()
        self.assertEqual(await self.count(), 0)

    async def test_they_come_soonest_first_whichever_day_is_listed(self):
        monday, friday = await self.visit(MONDAY, "08:00"), await self.visit(FRIDAY, "09:00")
        today = await self.visit(THURSDAY, "16:00")
        for visit, day in ((monday, MONDAY), (friday, FRIDAY), (today, THURSDAY)):
            await self.to_fix(visit, day)
        await self.result(await self.visit(FRIDAY, "10:00"), FRIDAY, "covered", rule.COVERED)
        for listed in (None, TUESDAY):
            shown = await self.the_page(day=listed)
            self.assertEqual([card.appointment_id for card in shown.to_fix], [ident(today), ident(friday), ident(monday)])
            self.assertEqual(shown.to_fix_total, 3)
        self.assertEqual([card.day for card in shown.to_fix], [THURSDAY, FRIDAY, MONDAY])
        self.assertTrue(all(card.status == "fix" and card.steps for card in shown.to_fix))

    async def test_only_visits_still_coming_are_to_fix(self):
        await self.to_fix(await self.visit(WEDNESDAY_BEFORE), WEDNESDAY_BEFORE)   # yesterday's
        await self.to_fix(await self.visit(FRIDAY, status="Broken"), FRIDAY)       # cancelled
        other = await self.another_clinic()
        theirs = await self.visit(FRIDAY, clinic=other)
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=other.id, kind=checks.VISIT, appointment_id=ident(theirs),
                                     patient_id=self.patient_of(theirs), visit_on=FRIDAY, state=checks.DONE,
                                     outcome="to_fix", reason=rule.MEMBER_ID, checked_at=NOW, created_at=NOW))
        await self.db.commit()
        shown = await self.the_page()
        self.assertEqual((shown.to_fix, shown.to_fix_total), ([], 0))

    async def test_a_visit_fixed_since_leaves_the_list(self):
        visit = await self.visit(FRIDAY)
        await self.to_fix(visit, FRIDAY, moment=NOW - timedelta(hours=1))
        self.assertEqual(((await self.the_page()).to_fix_total, await self.count()), (1, 1))
        self.assertEqual(await self.checked(visit), "done")   # Check again, after the fix
        shown = await self.the_page()
        self.assertEqual((shown.to_fix, shown.visits[0].status, await self.count()), ([], "covered", 0))

    async def test_a_visit_weeks_ahead_that_someone_checked_by_hand_is_listed_too(self):
        ahead = date(2027, 1, 12)
        visit = await self.visit(ahead)
        await self.to_fix(visit, ahead)
        self.assertEqual([card.appointment_id for card in (await self.the_page()).to_fix], [ident(visit)])

    async def test_more_than_the_page_sends_are_still_counted(self):
        with patch.object(page, "FIX_LIMIT", 2):
            for hour in (8, 9, 10):
                await self.to_fix(await self.visit(FRIDAY, f"{hour:02d}:00"), FRIDAY)
            shown = await self.the_page(day=MONDAY)
        self.assertEqual((len(shown.to_fix), shown.to_fix_total), (2, 3))
        self.assertEqual([card.starts_at for card in shown.to_fix], ["2026-12-18T08:00", "2026-12-18T09:00"])


# ------------------------------------------------------------------ what a person asks for

class CheckingAVisitTests(WithThePage):
    async def test_check_makes_the_persons_check_and_rings_the_worker(self):
        visit = await self.visit(FRIDAY)
        card = eligibility_visit_out(**await page.check_visit(self.db, self.clinic, ident(visit), by=self.chi, now=NOW))
        check = await self.only_check(visit)
        self.assertEqual((card.status, card.checked_by, card.check_id), ("checking", "Chi", check.id))
        self.assertEqual((check.state, check.asked_by, check.kind), (checks.DUE, ident(self.chi), checks.VISIT))
        self.assertEqual(self.unsaved_when_rung, [False])   # saved before the worker is rung

    async def test_check_again_asks_anew_after_a_result(self):
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.checked(visit, MEMBER_NOT_FOUND), "done")
        # At the very moment of the last answer, even: the check that waits is where the visit stands.
        card = eligibility_visit_out(**await page.check_visit(self.db, self.clinic, ident(visit), by=self.ada, now=NOW))
        self.assertEqual((card.status, len(await self.checks_of(visit))), ("checking", 2))
        self.assertEqual((await self.the_page()).to_fix, [])

    async def test_nothing_is_asked_for_another_clinics_visit_or_while_eligibility_is_off(self):
        other = await self.another_clinic()
        theirs = await self.visit(FRIDAY, clinic=other)
        with self.assertRaises(NotFound):
            await page.check_visit(self.db, self.clinic, ident(theirs), by=self.ada, now=NOW)
        mine = await self.visit(FRIDAY)
        self.settings.enabled = False
        await self.db.commit()
        for asked in (page.check_visit, page.pays_themselves):
            with self.assertRaises(Conflict) as refused:
                await asked(self.db, await self.the_clinic(), ident(mine), by=self.ada, now=NOW)
            self.assertEqual(refused.exception.detail, checks.NOT_ON)
        self.assertEqual(await self.all_checks(), [])
        self.rung.assert_not_awaited()

    async def test_paying_themselves_settles_the_visit_and_clears_its_notice(self):
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.checked(visit, MEMBER_NOT_FOUND), "done")
        self.assertTrue(await self.bell())
        card = eligibility_visit_out(**await page.pays_themselves(self.db, await self.the_clinic(), ident(visit),
                                                                 by=self.bola, now=NOW + timedelta(minutes=5)))
        self.assertEqual((card.status, card.checked_by), ("self_pay", "Bola"))
        await self.db.rollback()   # what was not saved by now would be gone
        self.assertEqual((await self.bell(), (await self.the_page()).to_fix), ([], []))
        self.assertEqual([check.outcome for check in await self.checks_of(visit)], ["to_fix", "self_pay"])
        self.rung.assert_not_awaited()   # nothing is left to ask


class CheckingADayTests(WithThePage):
    async def test_every_visit_without_a_check_is_asked_for_and_the_others_are_left(self):
        covered, fresh, paying, waiting, also_fresh = [await self.visit(FRIDAY, f"{hour:02d}:00") for hour in range(8, 13)]
        monday = await self.visit(MONDAY)
        await self.result(covered, FRIDAY, "covered", rule.COVERED)
        await checks.paying_themselves(self.db, self.clinic, ident(paying), by=self.ada.id, now=NOW)
        await self.asked_check(waiting)
        said = eligibility_day_checked_out(**await page.check_day(self.db, await self.the_clinic(), FRIDAY, by=self.chi, now=NOW))
        self.assertEqual(said.asked, 2)
        new = [check for check in await self.all_checks() if check.asked_by == ident(self.chi)]
        self.assertEqual({check.appointment_id for check in new}, {ident(fresh), ident(also_fresh)})
        self.assertTrue(all(check.state == checks.DUE and check.visit_on == FRIDAY for check in new))
        self.assertEqual(await self.checks_of(monday), [])
        self.assertEqual(self.unsaved_when_rung, [False])

    async def test_a_day_with_nothing_to_check_rings_nobody(self):
        await self.result(await self.visit(FRIDAY), FRIDAY, "covered", rule.COVERED)
        said = await page.check_day(self.db, await self.the_clinic(), FRIDAY, by=self.chi, now=NOW)
        self.assertEqual(said, {"asked": 0})
        self.rung.assert_not_awaited()

    async def test_a_day_that_passed_and_a_clinic_that_is_off_are_refused(self):
        await self.visit(WEDNESDAY_BEFORE)
        with self.assertRaises(Conflict) as refused:
            await page.check_day(self.db, self.clinic, WEDNESDAY_BEFORE, by=self.ada, now=NOW)
        self.assertEqual(refused.exception.detail, page.PAST_DAY)
        today = await self.visit(THURSDAY, "16:00")   # today itself can still be checked
        self.assertEqual(await page.check_day(self.db, self.clinic, THURSDAY, by=self.ada, now=NOW), {"asked": 1})
        self.settings.enabled = False
        await self.db.commit()
        with self.assertRaises(Conflict):
            await page.check_day(self.db, await self.the_clinic(), FRIDAY, by=self.ada, now=NOW)
        self.assertEqual(len(await self.all_checks()), 1)
        self.assertEqual((await self.only_check(today)).asked_by, ident(self.ada))

    async def test_one_press_asks_for_no_more_than_its_limit(self):
        for hour in (8, 9, 10):
            await self.visit(FRIDAY, f"{hour:02d}:00")
        with patch.object(page, "DAY_MOST", 2):
            said = await page.check_day(self.db, await self.the_clinic(), FRIDAY, by=self.ada, now=NOW)
        self.assertEqual((said, len(await self.all_checks())), ({"asked": 2}, 2))


# ------------------------------------------------------------------ Quick check

class FindingSomeoneOnFileTests(WithThePage):
    async def find(self, last_name="Johnson", **more) -> eligibility_people_out:
        return eligibility_people_out(**await page.find_people(self.db, await self.the_clinic(), last_name=last_name, **more))

    async def test_the_dental_system_is_searched_by_last_name_and_birth_date(self):
        self.system.found = [PracticePatient(77, "Sarah", "Johnson", "1990-03-03"), PracticePatient(78, "Sam", "Johnson", "")]
        found = await self.find("  Johnson ", birth_date=date(1990, 3, 3))
        self.assertEqual(self.system.asked, [("find_patients", "Johnson", "1990-03-03")])
        self.assertEqual([(one.patient_ref, one.name, one.birth_date) for one in found.items],
                         [("77", "Sarah Johnson", date(1990, 3, 3)), ("78", "Sam Johnson", None)])
        self.assertFalse(found.more)
        await self.find("O'Neil")
        self.assertEqual(self.system.asked[-1], ("find_patients", "O'Neil", ""))

    async def test_no_transaction_waits_on_the_dental_system(self):
        states = []

        async def note():
            states.append(self.db.in_transaction())
        self.system.during = note
        await self.find()
        self.assertEqual(states, [False])

    async def test_a_long_list_is_cut_and_says_so(self):
        self.system.found = [PracticePatient(100 + n, "Pat", "Johnson", "") for n in range(page.PEOPLE_LIMIT + 1)]
        found = await self.find()
        self.assertEqual((len(found.items), found.more), (page.PEOPLE_LIMIT, True))

    async def test_a_last_name_too_short_asks_nothing(self):
        for short in ("", " J ", "  "):
            with self.assertRaises(InvalidRequest):
                await self.find(short)
        self.assertEqual(self.system.asked, [])

    async def test_too_many_to_list_asks_for_the_birth_date(self):
        self.system.people_error = IncompleteAnswer("too many")
        with self.assertRaises(Conflict) as refused:
            await self.find()
        self.assertIn("Add the date of birth", refused.exception.detail)
        self.assertIn(SYSTEM, refused.exception.detail)

    async def test_a_dental_system_that_does_not_answer_says_so_and_logs_no_name(self):
        # A failure can carry what was asked in its own words: only its kind is logged.
        for trouble in (ProviderUnavailable("no answer for Johnson"), CircuitBreakerOpenError("open for Johnson")):
            self.system.people_error = trouble
            with self.assertLogs(page.logger, "WARNING") as logged, self.assertRaises(OperationFailed) as failed:
                await self.find("Johnson")
            self.assertEqual(failed.exception.detail, f"{SYSTEM} did not answer just now. Try again in a minute.")
            [record] = logged.records
            self.assertEqual(record.error_type, type(trouble).__name__)
            self.assertNotIn("Johnson", " ".join(str(value) for value in vars(record).values()))

    async def test_a_dental_system_fumisync_cannot_ask_is_refused_in_words(self):
        def none(clinic):
            raise LookupError("no adapter")
        with patch.object(page, "practice_system_for", none), self.assertRaises(Conflict) as refused:
            await self.find()
        self.assertEqual(refused.exception.detail, checks.NOT_ON)

    async def test_nobody_is_searched_for_while_eligibility_is_off(self):
        self.settings.enabled = False
        await self.db.commit()
        with self.assertRaises(Conflict):
            await self.find()
        self.assertEqual(self.system.asked, [])


class AQuickCheckOfSomeoneOnFileTests(WithThePage):
    async def quick(self, patient_ref=13, by=None) -> eligibility_quick_check_out:
        return eligibility_quick_check_out(**await page.quick_check_person(
            self.db, await self.the_clinic(), patient_ref, by=by or self.chi, now=NOW))

    async def read(self, check_id) -> eligibility_quick_check_out:
        return eligibility_quick_check_out(**await page.quick_check(self.db, await self.the_clinic(), check_id, now=NOW))

    async def test_their_name_comes_from_the_dental_system_and_the_worker_asks(self):
        out = await self.quick()
        [check] = await self.all_checks()
        self.assertEqual((out.id, out.name, out.status, out.checked_by, out.asked_at, out.patient_ref),
                         (check.id, "Elephant Dent", "checking", "Chi", "2026-12-17T15:00", "13"))
        self.assertEqual((check.kind, check.patient_ref, check.state, check.asked_by, check.appointment_id),
                         (checks.QUICK, 13, checks.DUE, ident(self.chi), None))
        self.assertEqual(self.system.asked, [("patient", 13)])
        self.assertEqual(self.unsaved_when_rung, [False])
        # The page reads it again until it is answered.
        self.assertEqual(await self.run_check(check), "done")
        read = await self.read(out.id)
        self.assertEqual((read.status, read.headline, read.insurer, read.holder, read.checked_at, read.checked_by),
                         ("covered", "Covered", "Metlife Dental", "self", "2026-12-17T15:00", "Chi"))

    async def test_no_transaction_waits_on_the_dental_system(self):
        states = []

        async def note():
            states.append(self.db.in_transaction())
        self.system.during = note
        await self.quick()
        self.assertEqual(states, [False])

    async def test_someone_the_dental_system_does_not_have_gets_no_check(self):
        with self.assertRaises(NotFound) as missing:
            await self.quick(404)
        self.assertEqual(missing.exception.detail, f"{SYSTEM} has no such patient.")
        self.assertEqual(await self.all_checks(), [])
        self.rung.assert_not_awaited()

    async def test_a_dental_system_that_does_not_answer_makes_no_check(self):
        self.system.people_error = ProviderUnavailable("down")
        with self.assertRaises(OperationFailed):
            await self.quick()
        self.assertEqual(await self.all_checks(), [])
        self.rung.assert_not_awaited()

    async def test_nothing_is_read_or_made_while_eligibility_is_off(self):
        self.settings.enabled = False
        await self.db.commit()
        with self.assertRaises(Conflict):
            await self.quick()
        self.assertEqual((self.system.asked, await self.all_checks()), ([], []))

    async def test_a_check_is_read_only_by_its_own_clinic_and_only_a_quick_check(self):
        out = await self.quick()
        other = await self.another_clinic()
        with self.assertRaises(NotFound):
            await page.quick_check(self.db, other, out.id, now=NOW)
        visit = await self.visit(FRIDAY)
        mine = await self.asked_check(visit)
        for check_id in (ident(mine), uuid4()):
            with self.assertRaises(NotFound) as missing:
                await page.quick_check(self.db, await self.the_clinic(), check_id, now=NOW)
            self.assertEqual(missing.exception.detail, page.NO_SUCH_CHECK)

    async def test_a_check_dropped_before_it_was_asked_is_not_found(self):
        # The clinic switched eligibility off before the worker got to it.
        out = await self.quick()
        self.settings.enabled = False
        await self.db.commit()
        self.assertEqual(await self.run_check(await self.db.get(EligibilityCheck, out.id)), "dropped")
        with self.assertRaises(NotFound):
            await page.quick_check(self.db, await self.the_clinic(), out.id, now=NOW)

    async def test_what_it_found_reads_like_a_visits_result(self):
        out = await self.quick()
        self.insurer.script = [MEMBER_NOT_FOUND]
        self.assertEqual(await self.run_check(await self.db.get(EligibilityCheck, out.id)), "done")
        read = await self.read(out.id)
        self.assertEqual((read.status, read.headline, read.fixed_by, len(read.steps)),
                         ("fix", "Metlife Dental can't find this member", "front_desk", 3))
        # They are on file: it is fixed in the dental system, and the page can check them again.
        self.assertEqual((read.detail, read.steps[1:], read.patient_ref),
                         (f"The member ID, name or date of birth in {SYSTEM} doesn't match Metlife Dental's records.",
                          [f"Fix what differs in {SYSTEM}.", "Press Check again."], "13"))


class AQuickCheckOfSomeoneNewTests(WithThePage):
    async def quick(self, **changes) -> eligibility_quick_check_out:
        asked = {"by": self.chi, "patient": JORDAN, "member_id": "W884122901", "payer_ref": "QNJCP",
                 "payer_id": "77777", "now": NOW, **changes}
        return eligibility_quick_check_out(**await page.quick_check_typed(self.db, await self.the_clinic(), **asked))

    async def test_it_is_asked_at_once_and_only_the_result_is_kept(self):
        out = await self.quick(member_id=" W88 4122901 ")
        await self.db.rollback()   # what was not saved by now would be gone
        [check] = await self.all_checks()
        self.assertEqual((out.id, out.name, out.status, out.headline, out.checked_by, out.checked_at),
                         (check.id, "Jordan Miles", "covered", "Covered", "Chi", "2026-12-17T15:00"))
        [question] = self.insurer.asked
        self.assertEqual((question.payer_id, question.member_id, question.policyholder, question.patient),
                         ("77777", "W884122901", JORDAN, None))
        self.assertEqual((check.kind, check.state, check.asked_by, check.patient_ref), (checks.QUICK, checks.DONE, ident(self.chi), None))
        kept = " ".join(str(getattr(check, column.name)) for column in EligibilityCheck.__table__.columns)
        self.assertNotIn("W884122901", kept)
        self.assertNotIn("1988", kept)
        self.rung.assert_not_awaited()   # nothing is left for the worker

    async def test_the_insurer_is_found_again_in_the_list_never_taken_from_the_browser(self):
        out = await self.quick(payer_ref=" QNJCP ", payer_id=" 77777 ")
        self.assertEqual((out.insurer, self.list.queries[-1], self.list.waited[-1]),
                         ("Delta Dental of California", "77777", True))
        for payer_ref, payer_id in (("NOPE1", "77777"), ("QNJCP", "00000"), ("QNJCP", "  ")):
            with self.assertRaises(InvalidRequest):
                await self.quick(payer_ref=payer_ref, payer_id=payer_id)
        self.assertEqual((len(self.insurer.asked), len(await self.all_checks())), (1, 1))

    async def test_an_insurer_fumisync_cannot_check_with_is_never_asked(self):
        self.list.answers["55555"] = [SMILE_CO]
        with self.assertRaises(Conflict) as refused:
            await self.quick(payer_ref="ENROL", payer_id="55555")
        self.assertIn("Smile Co", refused.exception.detail)
        self.assertEqual((self.insurer.asked, await self.all_checks()), ([], []))

    async def test_a_plan_someone_else_holds_names_both(self):
        holder = Person("Morgan", "Miles", date(1960, 1, 2))
        out = await self.quick(policyholder=holder, relationship=rule.CHILD)
        [question] = self.insurer.asked
        self.assertEqual((question.policyholder, question.patient, question.relationship), (holder, JORDAN, rule.CHILD))
        self.assertEqual((out.holder, out.name), ("child", "Jordan Miles"))

    async def test_a_policyholder_without_the_relationship_is_refused_and_a_relationship_alone_is_dropped(self):
        holder = Person("Morgan", "Miles", date(1960, 1, 2))
        for relationship in (None, "COUSIN"):
            with self.assertRaises(InvalidRequest):
                await self.quick(policyholder=holder, relationship=relationship)
        self.assertEqual(self.insurer.asked, [])
        await self.quick(relationship=rule.SPOUSE)   # their own plan: nobody to be related to
        self.assertEqual((self.insurer.asked[0].patient, self.insurer.asked[0].relationship), (None, None))

    async def test_a_member_id_too_short_asks_nothing(self):
        for member_id in ("", " 7 ", "  "):
            with self.assertRaises(InvalidRequest):
                await self.quick(member_id=member_id)
        self.assertEqual((self.insurer.asked, self.list.queries, await self.all_checks()), ([], [], []))

    async def test_what_the_insurer_could_not_match_comes_back_with_what_to_do(self):
        self.insurer.script = [MEMBER_NOT_FOUND]
        out = await self.quick()
        self.assertEqual((out.status, out.headline, out.patient_ref),
                         ("fix", "Delta Dental of California can't find this member", None))
        # Nobody in the dental system stands behind what was typed: the words speak of the card.
        self.assertEqual(out.detail,
                         "The member ID, name or date of birth typed doesn't match Delta Dental of California's records.")
        self.assertEqual(out.steps[1:], ["If a parent or spouse holds the plan, choose Someone else and type their "
                                         "details too.", "Correct what differs, and check again."])
        self.assertFalse(any(SYSTEM in text for text in (out.detail, *out.steps)))

    async def test_a_card_typed_with_its_policyholder_is_not_told_to_choose_someone_else(self):
        self.insurer.script = [MEMBER_NOT_FOUND]
        out = await self.quick(policyholder=Person("Morgan", "Miles", date(1960, 1, 2)), relationship=rule.CHILD)
        self.assertEqual((out.status, out.steps[-1]), ("fix", "Correct what differs, and check again."))
        self.assertFalse(any("Someone else" in step or SYSTEM in step for step in out.steps))

    async def test_no_transaction_waits_on_the_insurer_or_its_list(self):
        states = []

        async def note():
            states.append(self.db.in_transaction())
        self.searched.during = self.insurer.during = note
        await self.quick()
        self.assertEqual(states, [False, False])

    async def test_nothing_is_asked_while_eligibility_is_off(self):
        self.settings.enabled = False
        await self.db.commit()
        with self.assertRaises(Conflict):
            await self.quick()
        self.assertEqual((self.insurer.asked, self.list.queries), ([], []))

    async def test_the_insurer_search_is_the_clinic_teams_while_eligibility_is_on(self):
        self.list.answers["Delta"] = [DELTA_CA]
        found = await page.search_insurers(self.db, await self.the_clinic(), " Delta ")
        self.assertEqual(found, {"items": [{"ref": "QNJCP", "payer_id": "77777", "name": "Delta Dental of California",
                                            "checks": "supported"}]})
        self.settings.enabled = False
        await self.db.commit()
        with self.assertRaises(Conflict):
            await page.search_insurers(self.db, await self.the_clinic(), "Delta")


class RecentQuickChecksTests(WithThePage):
    async def quick(self, name: str, moment: datetime, *, clinic_id=None, **fields) -> EligibilityCheck:
        row = EligibilityCheck(**{
            "id": uuid4(), "clinic_id": clinic_id or self.clinic_id, "kind": checks.QUICK, "person_name": name,
            "asked_by": ident(self.ada), "state": checks.DONE, "outcome": "covered", "reason": rule.COVERED,
            "checked_at": moment, "created_at": moment, "insurer_name": "Cigna", **fields})
        self.db.add(row)
        await self.db.commit()
        return row

    async def test_the_newest_come_first_and_only_this_clinics_quick_checks(self):
        other = await self.another_clinic()
        await self.quick("Not Ours", NOW, clinic_id=other.id)
        await self.to_fix(await self.visit(FRIDAY), FRIDAY)   # a visit's check is not a Quick check
        await self.quick("Femi Adebayo", NOW - timedelta(days=1))
        await self.quick("Jordan Miles", NOW - timedelta(minutes=5))
        await self.quick("Chloe Martin", NOW - timedelta(hours=1), outcome="not_covered", reason=rule.INACTIVE_PLAN)
        await self.quick("Dropped", NOW, state=checks.DROPPED, outcome=None, checked_at=None)
        recent = (await self.the_page()).recent
        self.assertEqual([(one.name, one.status, one.checked_by) for one in recent],
                         [("Jordan Miles", "covered", "Ada"), ("Chloe Martin", "fix", "Ada"), ("Femi Adebayo", "covered", "Ada")])
        self.assertEqual([one.asked_at for one in recent],
                         ["2026-12-17T14:55", "2026-12-17T14:00", "2026-12-16T15:00"])
        self.assertEqual(recent[1].headline, "Cigna says this plan is not active")

    async def test_someone_on_file_can_be_checked_again_and_someone_typed_reads_of_the_card(self):
        not_found = {"outcome": "to_fix", "reason": rule.MEMBER_NOT_FOUND, "holder": "self"}
        await self.quick("On File", NOW - timedelta(minutes=1), patient_ref=13, **not_found)
        await self.quick("Typed In", NOW, **not_found)
        typed, on_file = (await self.the_page()).recent
        self.assertEqual((typed.name, typed.patient_ref, on_file.name, on_file.patient_ref),
                         ("Typed In", None, "On File", "13"))
        self.assertEqual((on_file.steps[-2:]), [f"Fix what differs in {SYSTEM}.", "Press Check again."])
        self.assertEqual(typed.steps[-1], "Correct what differs, and check again.")
        self.assertFalse(any(SYSTEM in text for text in (typed.detail, *typed.steps)))

    async def test_only_the_newest_few_are_sent(self):
        for minutes in range(page.RECENT + 2):
            await self.quick(f"Person {minutes}", NOW - timedelta(minutes=minutes))
        recent = (await self.the_page()).recent
        self.assertEqual([one.name for one in recent], [f"Person {minutes}" for minutes in range(page.RECENT)])


# ------------------------------------------------------------------ every check

class EveryCheckTests(WithThePage):
    async def pages(self, limit: int) -> list[eligibility_history_out]:
        read, cursor = [], {}
        while True:
            one = eligibility_history_out(**await page.history(self.db, await self.the_clinic(), limit=limit, now=NOW,
                                                               **cursor))
            read.append(one)
            if one.next is None:
                return read
            cursor = {"before": one.next.before, "after_id": one.next.after_id}

    async def test_a_visits_checks_and_quick_checks_come_newest_first_with_their_names(self):
        self.patient(14, "Sarah", "Johnson")
        visit = await self.visit(FRIDAY, pat_num=14)
        await self.to_fix(visit, FRIDAY, moment=NOW - timedelta(hours=3), asked_by=ident(self.bola))
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.QUICK, person_name="Jordan Miles",
                                     asked_by=ident(self.chi), state=checks.DONE, outcome="covered", reason=rule.COVERED,
                                     checked_at=NOW - timedelta(hours=2), created_at=NOW - timedelta(hours=2)))
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.VISIT, appointment_id=ident(visit),
                                     patient_id=self.patient_of(visit), visit_on=FRIDAY, state=checks.DROPPED,
                                     reason=checks.VISIT_MOVED, created_at=NOW - timedelta(hours=1)))
        other = await self.another_clinic()
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=other.id, kind=checks.QUICK, person_name="Not Ours",
                                     state=checks.DONE, outcome="covered", reason=rule.COVERED, checked_at=NOW, created_at=NOW))
        await self.db.commit()
        await self.asked_check(visit)   # being checked, now
        [only] = await self.pages(30)
        self.assertEqual([(item.kind, item.name, item.status, item.visit_on, item.checked_by, item.asked_at)
                          for item in only.items],
                         [("visit", "Sarah Johnson", "checking", FRIDAY, "Ada", "2026-12-17T15:00"),
                          ("quick", "Jordan Miles", "covered", None, "Chi", "2026-12-17T13:00"),
                          ("visit", "Sarah Johnson", "fix", FRIDAY, "Bola", "2026-12-17T12:00")])
        self.assertEqual(only.items[2].headline, "Metlife Dental can't find this member")

    async def test_the_words_name_the_day_of_the_visit_not_today(self):
        visit = await self.visit(MONDAY)
        await self.result(visit, MONDAY, "not_covered", rule.COVERAGE_ENDS, ends_on=FRIDAY)
        said = "Metlife Dental shows this plan ending on Dec 18, 2026. The visit is on Dec 21, 2026."
        self.assertEqual((await self.card(visit)).detail, said)
        self.assertEqual((await self.the_page(day=MONDAY)).visits[0].detail, said)
        [only] = await self.pages(30)
        self.assertEqual((only.items[0].headline, only.items[0].detail),
                         ("Coverage ends on Dec 18, 2026, before the visit", said))

    async def test_a_check_typed_from_a_card_reads_of_the_card_here_too(self):
        self.db.add(EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.QUICK, person_name="Jordan Miles",
                                     insurer_name="Cigna", holder="child", asked_by=ident(self.chi), state=checks.DONE,
                                     outcome="to_fix", reason=rule.MEMBER_ID, checked_at=NOW, created_at=NOW))
        await self.db.commit()
        [only] = await self.pages(30)
        self.assertEqual((only.items[0].kind, only.items[0].detail, only.items[0].steps[-1]),
                         ("quick", "Cigna doesn't recognise the member ID typed.", "Correct it, and check again."))

    async def test_a_check_keeps_the_name_of_who_was_asked_about(self):
        # The visit went to another patient afterwards. The insurer was asked about the first one:
        # their check must not turn up under the second one's name (review, 2026-12-19).
        self.patient(14, "Second", "Example")
        visit = await self.visit(FRIDAY)
        await self.result(visit, FRIDAY, "covered", rule.COVERED, moment=NOW - timedelta(hours=2))
        await self.give_to(visit, 14)
        await self.to_fix(visit, FRIDAY, moment=NOW - timedelta(hours=1))
        [only] = await self.pages(30)
        self.assertEqual([(item.name, item.status) for item in only.items],
                         [("Second Example", "fix"), ("Elephant Dent", "covered")])

    async def test_a_check_whose_visit_is_gone_still_names_who_was_asked_about(self):
        visit = await self.visit(FRIDAY)
        row = await self.to_fix(visit, FRIDAY)
        row.appointment_id = None   # what the database does when the appointment is deleted
        await self.db.commit()
        [only] = await self.pages(30)
        self.assertEqual([(item.name, item.status) for item in only.items], [("Elephant Dent", "fix")])
        row.patient_id = None       # and when the patient is deleted too
        await self.db.commit()
        [only] = await self.pages(30)
        self.assertEqual([(item.name, item.status) for item in only.items], [("Patient", "fix")])

    async def test_pages_neither_skip_nor_repeat_checks_made_at_the_same_moment(self):
        for hour in range(8, 15):
            await self.visit(FRIDAY, f"{hour:02d}:00")
        await page.check_day(self.db, await self.the_clinic(), FRIDAY, by=self.ada, now=NOW)   # seven, at one moment
        await self.to_fix(await self.visit(MONDAY), MONDAY, moment=NOW - timedelta(days=1))
        read = await self.pages(3)
        ids = [item.id for one in read for item in one.items]
        self.assertEqual(([len(one.items) for one in read], len(set(ids))), ([3, 3, 2], 8))
        self.assertEqual(set(ids), {check.id for check in await self.all_checks()})
        self.assertEqual(read[-1].items[-1].status, "fix")   # the oldest comes last

    async def test_a_page_is_never_longer_than_the_most(self):
        for hour in (8, 9, 10):
            await self.to_fix(await self.visit(FRIDAY, f"{hour:02d}:00"), FRIDAY)
        with patch.object(page, "HISTORY_MOST", 2):
            one = await page.history(self.db, await self.the_clinic(), limit=50, now=NOW)
        self.assertEqual((len(one["items"]), one["next"] is not None), (2, True))
        none = await page.history(self.db, await self.the_clinic(), limit=0, now=NOW)
        self.assertEqual(len(none["items"]), 1)


# ------------------------------------------------------------------ the routes

class TheRoutesTests(WithThePage):
    async def stranger(self) -> Users:
        user = Users(id=uuid4(), full_name="Stranger", email="stranger@elsewhere.example", password="x")
        self.db.add(user)
        await self.db.commit()
        return user

    def calls(self, visit, check_id, user):
        """Every route of the page, as this person would call it."""
        typed = eligibility_quick_check_in(
            patient=eligibility_card_person_in(first_name="Jordan", last_name="Miles", birth_date=date(1988, 4, 12)),
            member_id="W884122901", payer_ref="QNJCP", payer_id="77777")
        who = {"current_user": user, "db": self.db}
        return [
            lambda: routes.get_eligibility_page(self.clinic_id, day=None, start=None, **who),
            lambda: routes.check_visit(self.clinic_id, ident(visit), **who),
            lambda: routes.visit_pays_themselves(self.clinic_id, ident(visit), **who),
            lambda: routes.check_day(self.clinic_id, FRIDAY, **who),
            lambda: routes.find_people(self.clinic_id, last_name="Dent", birth_date=None, **who),
            lambda: routes.quick_check_person(self.clinic_id, patient_ref="13", **who),
            lambda: routes.search_insurers(self.clinic_id, query="77777", **who),
            lambda: routes.quick_check_typed(self.clinic_id, typed, **who),
            lambda: routes.get_quick_check(self.clinic_id, check_id, **who),
            lambda: routes.list_checks(self.clinic_id, before=None, after_id=None, limit=30, **who),
            lambda: routes.count_visits_to_fix(self.clinic_id, **who),
        ]

    async def a_quick_check(self) -> EligibilityCheck:
        row = EligibilityCheck(id=uuid4(), clinic_id=self.clinic_id, kind=checks.QUICK, person_name="Jordan Miles",
                               state=checks.DONE, outcome="covered", reason=rule.COVERED, checked_at=NOW, created_at=NOW)
        self.db.add(row)
        await self.db.commit()
        return row

    async def test_every_route_is_the_whole_clinic_teams_staff_included(self):
        visit, quick = await self.visit(FRIDAY), await self.a_quick_check()
        self.system.found = [PracticePatient(13, "Elephant", "Dent", "1984-02-29")]
        answers = [await call() for call in self.calls(visit, ident(quick), self.chi)]
        shown = eligibility_page_out(**answers[0])
        self.assertEqual((shown.enabled, shown.day, len(shown.visits)), (True, FRIDAY, 1))
        self.assertEqual(eligibility_visit_out(**answers[1]).status, "checking")
        self.assertEqual(eligibility_visit_out(**answers[2]).status, "self_pay")
        self.assertEqual(answers[3], {"asked": 0})
        self.assertEqual(eligibility_people_out(**answers[4]).items[0].patient_ref, "13")
        self.assertEqual(eligibility_quick_check_out(**answers[5]).status, "checking")
        self.assertEqual(answers[6]["items"][0]["name"], "Delta Dental of California")
        typed = eligibility_quick_check_out(**answers[7])
        self.assertEqual((typed.status, typed.name, typed.insurer), ("covered", "Jordan Miles", "Delta Dental of California"))
        self.assertEqual((self.insurer.asked[-1].policyholder, self.insurer.asked[-1].member_id),
                         (JORDAN, "W884122901"))
        self.assertEqual(eligibility_quick_check_out(**answers[8]).name, "Jordan Miles")
        # Paying themselves, the two Quick checks asked for here, and the one made before.
        self.assertEqual(len(eligibility_history_out(**answers[9]).items), 4)
        self.assertEqual(answers[10], {"count": 0})

    async def test_a_plan_someone_else_holds_is_passed_on_as_typed(self):
        typed = eligibility_quick_check_in(
            patient=eligibility_card_person_in(first_name="Jordan", last_name="Miles", birth_date=date(1988, 4, 12)),
            policyholder=eligibility_card_person_in(first_name="Morgan", last_name="Miles", birth_date=date(1960, 1, 2)),
            relationship="CHILD", member_id="W884122901", payer_ref="QNJCP", payer_id="77777")
        out = eligibility_quick_check_out(**await routes.quick_check_typed(self.clinic_id, typed, current_user=self.chi,
                                                                          db=self.db))
        [question] = self.insurer.asked
        self.assertEqual((question.policyholder, question.patient, question.relationship, out.holder),
                         (Person("Morgan", "Miles", date(1960, 1, 2)), JORDAN, rule.CHILD, "child"))

    async def test_nobody_outside_the_clinics_team_opens_any_of_it(self):
        visit, quick, stranger = await self.visit(FRIDAY), await self.a_quick_check(), await self.stranger()
        for call in self.calls(visit, ident(quick), stranger):
            with self.assertRaises(HTTPException) as refused:
                await call()
            self.assertEqual(refused.exception.status_code, 403)
        self.assertEqual((len(await self.all_checks()), self.system.asked, self.insurer.asked), (1, [], []))
        self.rung.assert_not_awaited()

    async def test_the_routes_read_the_real_clock_and_the_page_can_be_asked_for_a_day(self):
        visit = await self.visit(TUESDAY)
        shown = eligibility_page_out(**await routes.get_eligibility_page(
            self.clinic_id, day=TUESDAY, start=MONDAY, current_user=self.ada, db=self.db))
        self.assertEqual((shown.now, shown.day, shown.days[0].day, [card.appointment_id for card in shown.visits]),
                         ("2026-12-17T15:00", TUESDAY, MONDAY, [ident(visit)]))

    async def test_the_list_of_every_check_reads_on_from_where_a_page_ended(self):
        for hour in (8, 9, 10):
            await self.to_fix(await self.visit(FRIDAY, f"{hour:02d}:00"), FRIDAY, moment=NOW - timedelta(hours=hour))
        who = {"current_user": self.chi, "db": self.db}
        first = eligibility_history_out(**await routes.list_checks(self.clinic_id, before=None, after_id=None, limit=2, **who))
        rest = eligibility_history_out(**await routes.list_checks(
            self.clinic_id, before=first.next.before, after_id=first.next.after_id, limit=2, **who))
        self.assertEqual(([item.asked_at for item in first.items], [item.asked_at for item in rest.items], rest.next),
                         (["2026-12-17T07:00", "2026-12-17T06:00"], ["2026-12-17T05:00"], None))

    async def test_people_are_searched_for_by_the_birth_date_given(self):
        await routes.find_people(self.clinic_id, last_name="Dent", birth_date=date(1984, 2, 29), current_user=self.chi,
                                 db=self.db)
        self.assertEqual(self.system.asked, [("find_patients", "Dent", "1984-02-29")])

    def test_what_is_typed_from_a_card_is_tidied_and_checked(self):
        typed = eligibility_card_person_in(first_name="  Mary   Ann ", last_name=" O'Neil ", birth_date=date(1990, 3, 3))
        self.assertEqual((typed.first_name, typed.last_name), ("Mary Ann", "O'Neil"))
        for wrong in ({"first_name": "  "}, {"last_name": "x" * 61}, {"birth_date": date(1899, 12, 31)},
                      {"birth_date": date.today() + timedelta(days=1)}):
            with self.assertRaises(ValidationError):
                eligibility_card_person_in(**{"first_name": "Jordan", "last_name": "Miles",
                                              "birth_date": date(1988, 4, 12), **wrong})

    def test_a_quick_check_names_the_policyholder_and_the_relationship_together(self):
        base = {"patient": {"first_name": "Jordan", "last_name": "Miles", "birth_date": "1988-04-12"},
                "member_id": "W884122901", "payer_ref": "QNJCP", "payer_id": "77777"}
        holder = {"first_name": "Morgan", "last_name": "Miles", "birth_date": "1960-01-02"}
        self.assertIsNone(eligibility_quick_check_in(**base).policyholder)
        both = eligibility_quick_check_in(**base, policyholder=holder, relationship="SPOUSE")
        self.assertEqual((both.policyholder.first_name, both.relationship), ("Morgan", "SPOUSE"))
        for wrong in ({"policyholder": holder}, {"relationship": "CHILD"},
                      {"policyholder": holder, "relationship": "COUSIN"}, {"member_id": "7"}, {"payer_ref": ""},
                      {"payer_id": ""}):
            with self.assertRaises(ValidationError):
                eligibility_quick_check_in(**{**base, **wrong})
