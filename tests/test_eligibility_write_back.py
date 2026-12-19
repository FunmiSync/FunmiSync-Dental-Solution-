"""Writing the day back to the dental system (eligibility, step 6): services.eligibility.write_back.

- What is owed: only a "covered" answer the insurer itself just gave, for a clinic that left the
  switch on, in a dental system FumiSync can write to.
- The write: the patient's plan and the day the insurer answered, on the clinic's own calendar;
  outside any transaction; by one worker only.
- A dental system that does not answer is tried again later, then left alone; one that refuses is
  not tried again; a clinic that switched it off since gets nothing written.
- The job and the sweep, the Open Dental call itself, and the switch on the settings page.

SQLite, a fake dental system and a fake insurer. No request leaves this machine. December 2026:
the 17th is a Thursday, the 18th a Friday, the 21st a Monday.
"""
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException
from sqlalchemy import update

from app.controllers.workspaces import eligibility_settings as routes
from app.domain.errors import CredentialsRejected, NotFound, ProviderBusy, ProviderUnavailable, RequestRefused
from app.infrastructure import database, line_queue, work_lock
from app.infrastructure.workers import appointments as sweep_worker
from app.infrastructure.workers import eligibility as worker
from app.integrations.practice.nexhealth.adapter import INSTALLED_SYSTEMS
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.ports import PracticeVerification
from app.integrations.practice.registry import writes_verification
from app.models.entities import (
    Audit_logs, ClinicEligibility, Dso, EligibilityCheck, RegisteredClinics, RoleAssignment, RoleType, ScopeType, Users,
)
from app.schemas.api import eligibility_settings_in, eligibility_settings_out
from app.services.eligibility import checks, settings, write_back
from app.services.errors import Conflict
from sqlalchemy import select
from test_eligibility_checks import (
    FRIDAY, MEMBER_NOT_FOUND, MONDAY, NOT_ANSWERING, NOW, THURSDAY, WithChecks, active, at, ident, utc,
)
from test_eligibility_insurance import coverage, person
from test_eligibility_settings import INACTIVE, PENDING

OWED, WRITTEN, NOT_WRITTEN = write_back.OWED, write_back.WRITTEN, write_back.NOT_WRITTEN
DOWN = ProviderUnavailable("the dental system did not answer")


class WithWriteBack(WithChecks):
    async def covered(self, visit=None, *, now=NOW, answer=None) -> EligibilityCheck:
        """A visit's check, asked by a person and answered by the insurer."""
        visit = visit or await self.visit(FRIDAY)
        self.insurer.usual = answer or active()
        check = await self.asked_check(visit, now)
        await self.run_check(check, now)
        return check

    async def saved(self, check) -> EligibilityCheck:
        return await self.db.scalar(select(EligibilityCheck).where(EligibilityCheck.id == ident(check))
                                    .execution_options(populate_existing=True))

    async def owes(self, check) -> tuple:
        row = await self.saved(check)
        return row.write_back, row.coverage_ref, utc(row.write_due_at), row.write_tries, utc(row.written_at)

    async def write(self, check, now=NOW):
        return await write_back.write(self.db, ident(check), now=now)

    async def chosen(self) -> ClinicEligibility:
        return await self.db.scalar(select(ClinicEligibility).where(ClinicEligibility.clinic_id == ident(self.clinic))
                                    .execution_options(populate_existing=True))


# ------------------------------------------------------------------ what is owed

class WhatIsOwedTests(WithWriteBack):
    async def test_a_covered_answer_owes_its_day_to_the_patients_plan_at_once(self):
        check = await self.covered()
        self.assertEqual(await self.owes(check), (OWED, 18, NOW, 0, None))
        self.assertEqual(self.system.verified, [])    # owed with the result; written by the job, after

    async def test_only_covered_earns_the_day(self):
        ended = active(end=date(2026, 11, 30))
        answers = {"member not found": MEMBER_NOT_FOUND, "plan not active": INACTIVE, "coverage ended": ended,
                   "still confirming": PENDING}
        for number, (name, answer) in enumerate(answers.items()):
            with self.subTest(name):
                check = await self.covered(await self.visit(FRIDAY, f"{10 + number}:00"), answer=answer)
                self.assertNotEqual((await self.saved(check)).outcome, "covered")
                self.assertEqual(await self.owes(check), (None, None, None, 0, None))

    async def test_an_insurer_that_does_not_answer_owes_nothing_until_it_says_covered(self):
        visit = await self.visit(MONDAY)
        self.insurer.script = [NOT_ANSWERING]
        check = await self.asked_check(visit)
        self.assertEqual(await self.run_check(check), "later")
        self.assertEqual(await self.owes(check), (None, None, None, 0, None))
        answered = NOW + timedelta(minutes=1)
        self.assertEqual(await self.run_check(check, answered), "done")
        self.assertEqual(await self.owes(check), (OWED, 18, answered, 0, None))

    async def test_no_insurance_and_paying_themselves_owe_nothing(self):
        self.system.people[14] = person(14, "Giraffe", "Dent")
        none_on_file = await self.covered(await self.visit(FRIDAY, "10:00", pat_num=14))
        paying = await checks.paying_themselves(self.db, self.clinic, ident(await self.visit(FRIDAY, "11:00")),
                                                by=ident(self.ada), now=NOW)
        await self.db.commit()
        for check in (none_on_file, paying):
            self.assertEqual((await self.owes(check))[0], None)

    async def test_an_answer_counted_from_an_earlier_check_owes_nothing_again(self):
        quick = await checks.quick_check(self.db, self.clinic, 13, name="Elephant Dent", by=ident(self.ada), now=NOW)
        await self.db.commit()
        await self.run_check(quick)
        self.assertEqual(await self.owes(quick), (OWED, 18, NOW, 0, None))    # a Quick check of someone on file
        visit = await self.visit(FRIDAY, booked=NOW)
        own = await self.planned_check(visit, NOW + timedelta(minutes=5))
        await self.run_check(own, NOW + timedelta(minutes=5))
        counted = await self.saved(own)
        self.assertEqual((counted.outcome, counted.counted_from, len(self.insurer.asked)), ("covered", ident(quick), 1))
        self.assertEqual(await self.owes(own), (None, None, None, 0, None))

    async def test_each_answer_a_person_asks_for_owes_its_own_day(self):
        visit = await self.visit(MONDAY)
        first = await self.covered(visit)
        again = await self.covered(visit, now=at(FRIDAY, 9))
        self.assertEqual([(await self.owes(check))[:3] for check in (first, again)],
                         [(OWED, 18, NOW), (OWED, 18, at(FRIDAY, 9))])

    async def test_a_clinic_that_switched_the_writing_off_is_owed_nothing(self):
        (await self.chosen()).write_back = False
        await self.db.commit()
        check = await self.covered()
        self.assertEqual(((await self.saved(check)).outcome, await self.owes(check)), ("covered", (None, None, None, 0, None)))

    async def test_a_dental_system_fumisync_cannot_write_to_is_owed_nothing(self):
        with patch.object(write_back, "writes_verification", lambda provider: False):
            check = await self.covered()
        self.assertEqual(await self.owes(check), (None, None, None, 0, None))

    def test_only_open_dental_can_be_written_to(self):
        self.assertTrue(writes_verification("opendental"))
        self.assertTrue(issubclass(OpenDentalPractice, PracticeVerification))
        for system in INSTALLED_SYSTEMS:
            self.assertFalse(writes_verification(system.provider))
            self.assertFalse(issubclass(system, PracticeVerification))
        self.assertFalse(writes_verification("something else"))


# ------------------------------------------------------------------ the write

class TheWriteTests(WithWriteBack):
    async def test_the_plan_gets_the_day_the_insurer_answered(self):
        check = await self.covered()
        self.assertEqual(await self.write(check, NOW + timedelta(seconds=5)), "written")
        self.assertEqual(self.system.verified, [(18, THURSDAY)])
        self.assertEqual(await self.owes(check), (WRITTEN, 18, None, 1, NOW + timedelta(seconds=5)))
        self.assertIsNone(await self.write(check, NOW + timedelta(minutes=10)))   # once
        self.assertEqual(len(self.system.verified), 1)

    async def test_the_day_is_the_clinics_own(self):
        self.clinic.clinic_timezone = "America/New_York"
        await self.db.commit()
        late = at(FRIDAY, 3)                           # 22:00 on Thursday in New York
        check = await self.covered(await self.visit(MONDAY), now=late)
        await self.write(check, late)
        self.assertEqual(self.system.verified, [(18, THURSDAY)])

    async def test_the_dental_system_is_told_outside_any_transaction(self):
        check = await self.covered()
        states, told = [], self.system.mark_verified

        async def noting(coverage_id, on):
            states.append(self.db.in_transaction())
            await told(coverage_id, on)
        self.system.mark_verified = noting
        await self.write(check)
        self.assertEqual((states, self.system.verified), ([False], [(18, THURSDAY)]))

    async def test_one_worker_writes_it(self):
        check = await self.covered()
        second, told = [], self.system.mark_verified

        async def another_job_finds_it(coverage_id, on):
            second.append(await write_back.write(self.db, ident(check), now=NOW + timedelta(seconds=30)))
            await told(coverage_id, on)
        self.system.mark_verified = another_job_finds_it
        self.assertEqual(await self.write(check), "written")
        self.assertEqual((second, len(self.system.verified)), ([None], 1))

    async def test_a_worker_that_was_overtaken_leaves_the_other_ones_word(self):
        # The first worker's write took longer than its hold: another took the day, and tries it now.
        check = await self.covered()
        told = self.system.mark_verified

        async def overtaken(coverage_id, on):
            await self.db.execute(update(EligibilityCheck).where(EligibilityCheck.id == ident(check))
                                  .values(write_tries=2, write_due_at=NOW + timedelta(minutes=4))
                                  .execution_options(synchronize_session=False))
            await self.db.commit()
            await told(coverage_id, on)
        self.system.mark_verified = overtaken
        self.assertIsNone(await self.write(check))
        self.assertEqual((await self.owes(check))[:4], (OWED, 18, NOW + timedelta(minutes=4), 2))

    async def test_a_day_not_yet_due_waits(self):
        check = await self.covered()
        self.assertFalse(await write_back.any_due(self.db, now=NOW - timedelta(seconds=1)))
        self.assertIsNone(await self.write(check, NOW - timedelta(seconds=1)))
        self.assertTrue(await write_back.any_due(self.db, now=NOW))
        self.assertEqual((self.system.verified, (await self.owes(check))[3]), ([], 0))

    async def test_a_dental_system_that_does_not_answer_is_tried_again_later_and_then_left(self):
        check = await self.covered(await self.visit(MONDAY))
        self.system.verify_errors = [DOWN, ProviderBusy("slow down"), RuntimeError("anything else"), DOWN, DOWN]
        moment, waits = NOW, []
        for tries in range(1, 5):
            with self.assertLogs(write_back.logger, "WARNING") as logged:
                self.assertEqual(await self.write(check, moment), "later")
            state, _, due, counted, _ = await self.owes(check)
            self.assertEqual((state, counted), (OWED, tries))
            self.assertIsNone(await self.write(check, due - timedelta(seconds=1)))   # not before its time
            waits.append(due - moment)
            moment = due
        self.assertEqual(waits, [timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=6)])
        with self.assertLogs(write_back.logger, "ERROR") as logged:
            self.assertEqual(await self.write(check, moment), "not_written")
        self.assertEqual(await self.owes(check), (NOT_WRITTEN, 18, None, 5, None))
        self.assertEqual((logged.records[0].check_id, logged.records[0].error_type, logged.records[0].tries),
                         (str(ident(check)), "ProviderUnavailable", 5))
        self.assertFalse(await write_back.any_due(self.db, now=moment + timedelta(days=1)))
        self.assertEqual(self.system.verified, [])

    async def test_a_later_try_still_writes_the_day_the_insurer_answered(self):
        check = await self.covered(await self.visit(MONDAY))
        self.system.verify_errors = [DOWN, DOWN, DOWN]
        moment = NOW
        for _ in range(3):
            with self.assertLogs(write_back.logger, "WARNING"):
                await self.write(check, moment)
            moment = (await self.owes(check))[2]
        self.assertEqual(moment.date(), THURSDAY)                # 17:35 the same day
        next_day = at(FRIDAY, 9)
        self.assertEqual(await self.write(check, next_day), "written")
        self.assertEqual(self.system.verified, [(18, THURSDAY)])
        self.assertEqual(await self.owes(check), (WRITTEN, 18, None, 4, next_day))

    async def test_an_older_day_is_never_written_over_a_newer_one(self):
        # Thursday: covered, but the dental system is down, so the day waits. Friday: the patient is
        # checked again and that day goes in. Then Thursday's write comes up again (review, 2026-12-19).
        visit = await self.visit(MONDAY)
        thursday = await self.covered(visit)
        self.system.verify_errors = [DOWN]
        with self.assertLogs(write_back.logger, "WARNING"):
            self.assertEqual(await self.write(thursday), "later")
        friday = await self.covered(visit, now=at(FRIDAY, 9))
        self.assertEqual(await self.write(friday, at(FRIDAY, 9)), "written")
        with self.assertLogs(write_back.logger, "INFO") as logged:
            self.assertEqual(await self.write(thursday, at(FRIDAY, 9, 5)), "not_written")
        self.assertEqual(self.system.verified, [(18, FRIDAY)])       # Thursday's never went out after it
        self.assertEqual(logged.records[0].check_id, str(ident(thursday)))
        # Thursday's first try was never answered. A dental system that was only slow may have
        # taken that request all the same, after Friday's day went in: Friday's is sent once
        # more, so it is the day that stands there (the same date again changes nothing).
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday)], [NOT_WRITTEN, OWED])
        self.assertEqual((await self.owes(friday))[2:4], (at(FRIDAY, 9, 5), 0))
        self.assertEqual((logged.records[1].check_id, logged.records[1].newer_check_id),
                         (str(ident(thursday)), str(ident(friday))))
        self.assertEqual(await self.write(friday, at(FRIDAY, 9, 5)), "written")
        self.assertEqual(self.system.verified, [(18, FRIDAY), (18, FRIDAY)])
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday)], [NOT_WRITTEN, WRITTEN])
        self.assertFalse(await write_back.any_due(self.db, now=at(MONDAY, 9)))    # and that is the end of it

    async def test_an_older_day_that_never_went_out_sends_the_newer_one_no_second_time(self):
        visit = await self.visit(MONDAY)
        thursday = await self.covered(visit)
        friday = await self.covered(visit, now=at(FRIDAY, 9))
        self.assertEqual(await self.write(friday, at(FRIDAY, 9)), "written")
        self.assertEqual(await self.write(thursday, at(FRIDAY, 9, 1)), "not_written")   # its first turn: nothing was sent
        self.assertEqual(self.system.verified, [(18, FRIDAY)])
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday)], [NOT_WRITTEN, WRITTEN])

    async def test_the_day_sent_again_is_the_newest_of_them(self):
        # Three days for one plan. Thursday's write was never answered; Friday's and Monday's went
        # in. When Thursday's turn comes again, Monday's is the day that must stand there.
        visit = await self.visit(date(2026, 12, 23))
        thursday = await self.covered(visit)
        self.system.verify_errors = [DOWN]
        with self.assertLogs(write_back.logger, "WARNING"):
            await self.write(thursday)
        friday = await self.covered(visit, now=at(FRIDAY, 9))
        self.assertEqual(await self.write(friday, at(FRIDAY, 9)), "written")
        monday = await self.covered(visit, now=at(MONDAY, 9))
        self.assertEqual(await self.write(monday, at(MONDAY, 9)), "written")
        with self.assertLogs(write_back.logger, "INFO"):
            self.assertEqual(await self.write(thursday, at(MONDAY, 9, 5)), "not_written")
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday, monday)],
                         [NOT_WRITTEN, WRITTEN, OWED])
        self.assertEqual(await write_back.write_due(self.db, now=at(MONDAY, 9, 5)), {"written": 1, "more_due": False})
        self.assertEqual(self.system.verified, [(18, FRIDAY), (18, MONDAY), (18, MONDAY)])

    async def test_a_newer_day_waits_while_an_older_one_is_on_its_way(self):
        # Thursday's day is on its way to a slow dental system when Friday's answer comes in and
        # another worker takes Friday's write. Sent beside it, Friday's could arrive first and
        # Thursday's last, and the plan would show the older day (review, 2026-12-19). One write
        # at a time for a plan: Friday's waits its turn, and goes after Thursday's has landed.
        visit = await self.visit(MONDAY)
        thursday = await self.covered(visit)
        beside = []

        async def fridays_answer_comes_in(coverage_id, on):
            self.system.verifying = None
            beside.append(await self.covered(visit, now=at(FRIDAY, 9)))
            beside.append(await self.write(beside[0], at(FRIDAY, 9)))
        self.system.verifying = fridays_answer_comes_in
        with self.assertNoLogs(write_back.logger, "WARNING"):
            self.assertEqual(await self.write(thursday, at(FRIDAY, 9)), "written")
        friday, became = beside
        self.assertEqual((became, self.system.verified), ("later", [(18, THURSDAY)]))
        # A wait, not a failed try: none of Friday's retries is used.
        self.assertEqual((await self.owes(friday))[:4], (OWED, 18, at(FRIDAY, 9) + write_back.PLAN_BUSY_FOR, 0))
        self.assertEqual(await write_back.write_due(self.db, now=at(FRIDAY, 9) + write_back.PLAN_BUSY_FOR),
                         {"written": 1, "more_due": False})
        self.assertEqual(self.system.verified, [(18, THURSDAY), (18, FRIDAY)])   # the newer day arrives last
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday)], [WRITTEN, WRITTEN])

    async def test_an_older_day_that_comes_up_while_the_newer_is_on_its_way_is_left(self):
        # The other way round: Friday's day is on its way when Thursday's put-off write comes up.
        visit = await self.visit(MONDAY)
        thursday = await self.covered(visit)
        self.system.verify_errors = [DOWN]
        with self.assertLogs(write_back.logger, "WARNING"):
            await self.write(thursday)
        friday = await self.covered(visit, now=at(FRIDAY, 9))
        beside = []

        async def thursdays_comes_up(coverage_id, on):
            self.system.verifying = None
            beside.append(await self.write(thursday, at(FRIDAY, 9)))
        self.system.verifying = thursdays_comes_up
        self.assertEqual(await self.write(friday, at(FRIDAY, 9)), "written")
        self.assertEqual((beside, self.system.verified), (["later"], [(18, FRIDAY)]))
        self.assertEqual((await self.owes(thursday))[3], 1)                    # the wait used no try
        with self.assertLogs(write_back.logger, "INFO"):
            self.assertEqual(await self.write(thursday, at(FRIDAY, 9, 1)), "not_written")
        self.assertEqual(self.system.verified, [(18, FRIDAY)])

    async def test_waiting_for_the_plan_uses_up_no_try_however_long(self):
        check = await self.covered()
        busy = write_back._plan_lock(await self.db.get(RegisteredClinics, ident(self.clinic), populate_existing=True), 18)
        work_lock._held_here.add(busy)
        self.addCleanup(work_lock._held_here.discard, busy)
        moment = NOW
        with self.assertNoLogs(write_back.logger, "WARNING"):
            for _ in range(len(write_back.RETRY_AFTER) + 3):                   # more waits than there are tries
                self.assertEqual(await self.write(check, moment), "later")
                moment += write_back.PLAN_BUSY_FOR
        self.assertEqual((await self.owes(check))[:4], (OWED, 18, moment, 0))
        self.assertEqual(self.system.verified, [])                             # the dental system was not asked
        # Another plan's day is nobody's to wait for.
        self.system.people[14] = person(14, "Giraffe", "Dent", "1980-05-05")
        self.system.plans[14] = [coverage(coverage_id=19, policyholder_id=14, member_id="55566677")]
        other = await self.covered(await self.visit(FRIDAY, "11:00", pat_num=14))
        self.assertEqual(await self.write(other), "written")
        work_lock._held_here.discard(busy)
        self.assertEqual(await self.write(check, moment), "written")
        self.assertEqual(((await self.owes(check))[3], self.system.verified), (1, [(19, THURSDAY), (18, THURSDAY)]))

    async def test_a_newer_day_written_while_an_older_one_was_on_its_way_is_sent_again(self):
        # The plan's turn is kept by a lock on a database connection. Should that connection be
        # lost while Thursday's day is on its way, another worker writes Friday's, and Thursday's
        # lands last. Thursday's writer looks once more when its own has landed: Friday's day is
        # owed again, and is the one that stands.
        visit = await self.visit(MONDAY)
        thursday = await self.covered(visit)
        beside = []

        async def the_lock_is_lost_and_fridays_is_written(coverage_id, on):
            self.system.verifying = None
            work_lock._held_here.clear()
            beside.append(await self.covered(visit, now=at(FRIDAY, 9)))
            beside.append(await self.write(beside[0], at(FRIDAY, 9)))
        self.system.verifying = the_lock_is_lost_and_fridays_is_written
        with self.assertLogs(write_back.logger, "INFO") as logged:
            self.assertEqual(await self.write(thursday, at(FRIDAY, 9)), "written")
        friday, became = beside
        self.assertEqual((became, self.system.verified), ("written", [(18, FRIDAY), (18, THURSDAY)]))   # the older, last
        self.assertEqual((logged.records[0].check_id, logged.records[0].newer_check_id),
                         (str(ident(thursday)), str(ident(friday))))
        self.assertEqual((await self.owes(friday))[:4], (OWED, 18, at(FRIDAY, 9), 0))
        self.assertEqual(await write_back.write_due(self.db, now=at(FRIDAY, 9, 1)), {"written": 1, "more_due": False})
        self.assertEqual(self.system.verified, [(18, FRIDAY), (18, THURSDAY), (18, FRIDAY)])
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday)], [WRITTEN, WRITTEN])
        self.assertFalse(await write_back.any_due(self.db, now=at(MONDAY, 9)))

    async def sharing_one_database(self, shares: bool = True) -> RegisteredClinics:
        """Another clinic of this clinic's DSO. shares: its clinics keep their patients in one
        dental database, so a plan's id means the same plan at both."""
        owner_id = await self.db.scalar(select(RegisteredClinics.owner_id).where(RegisteredClinics.id == ident(self.clinic)))
        dso = Dso(id=uuid4(), name="Bright Smiles", user_id=owner_id, shares_practice_database=shares)
        self.db.add(dso)
        await self.db.flush()
        other = await self.another_clinic()
        await self.db.execute(update(RegisteredClinics).where(RegisteredClinics.id.in_([ident(self.clinic), ident(other)]))
                              .values(dso_id=dso.id).execution_options(synchronize_session=False))
        await self.db.commit()
        return other

    async def covered_at(self, clinic, visit, now) -> EligibilityCheck:
        self.insurer.usual = active()
        check = await checks.ask(self.db, clinic, ident(visit), by=ident(self.ada), now=now)
        await self.db.commit()
        await self.run_check(check, now)
        return check

    async def test_clinics_that_share_one_dental_database_are_one_plans_writers(self):
        # The patient is seen at two clinics of a DSO that keeps one database. Thursday's answer
        # at this clinic waits (the dental system was down); Friday's, at the other, goes in.
        # Thursday's must not go over it, though another clinic found the newer day.
        other = await self.sharing_one_database()
        thursday = await self.covered(await self.visit(MONDAY))
        self.system.verify_errors = [DOWN]
        with self.assertLogs(write_back.logger, "WARNING"):
            await self.write(thursday)
        friday = await self.covered_at(other, await self.visit(MONDAY, "11:00", clinic=other), at(FRIDAY, 9))
        self.assertEqual((await self.owes(friday))[:2], (OWED, 18))
        self.assertEqual(await self.write(friday, at(FRIDAY, 9)), "written")
        with self.assertLogs(write_back.logger, "INFO"):
            self.assertEqual(await self.write(thursday, at(FRIDAY, 9, 5)), "not_written")
        self.assertEqual(self.system.verified, [(18, FRIDAY)])
        # And one write at a time for the plan, whichever clinic's worker has it.
        clinics = [await self.db.get(RegisteredClinics, ident(clinic), populate_existing=True) for clinic in (self.clinic, other)]
        self.assertEqual(write_back._plan_lock(clinics[0], 18), write_back._plan_lock(clinics[1], 18))
        self.assertNotEqual(write_back._plan_lock(clinics[0], 18), write_back._plan_lock(clinics[0], 19))

    async def test_another_clinics_plan_with_the_same_number_is_another_plan(self):
        # Two clinics of one DSO, each with a dental database of its own: plan 18 there is
        # somebody else's.
        other = await self.sharing_one_database(shares=False)
        thursday = await self.covered(await self.visit(MONDAY))
        friday = await self.covered_at(other, await self.visit(MONDAY, "11:00", clinic=other), at(FRIDAY, 9))
        self.assertEqual(await self.write(friday, at(FRIDAY, 9)), "written")
        self.assertEqual(await self.write(thursday, at(FRIDAY, 9, 5)), "written")
        self.assertEqual(self.system.verified, [(18, FRIDAY), (18, THURSDAY)])
        clinics = [await self.db.get(RegisteredClinics, ident(clinic), populate_existing=True) for clinic in (self.clinic, other)]
        self.assertNotEqual(write_back._plan_lock(clinics[0], 18), write_back._plan_lock(clinics[1], 18))

    async def test_an_older_day_is_left_while_a_newer_one_is_still_owed(self):
        # Both wait (the job had not come round yet): whichever comes up first, only the newer day goes in.
        visit = await self.visit(MONDAY)
        thursday = await self.covered(visit)
        friday = await self.covered(visit, now=at(FRIDAY, 9))
        self.assertEqual(await write_back.write_due(self.db, now=at(FRIDAY, 9, 1)),
                         {"not_written": 1, "written": 1, "more_due": False})
        self.assertEqual(self.system.verified, [(18, FRIDAY)])
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday)], [NOT_WRITTEN, WRITTEN])

    async def test_another_plans_newer_day_holds_nothing_back(self):
        first = await self.covered(await self.visit(FRIDAY, "10:00"))
        self.system.people[14] = person(14, "Giraffe", "Dent", "1980-05-05")
        self.system.plans[14] = [coverage(coverage_id=19, policyholder_id=14, member_id="55566677")]
        later = NOW + timedelta(hours=1)
        second = await self.covered(await self.visit(FRIDAY, "11:00", pat_num=14), now=later)
        self.assertEqual(await self.write(second, later), "written")
        self.assertEqual(await self.write(first, later), "written")
        self.assertEqual(self.system.verified, [(19, THURSDAY), (18, THURSDAY)])

    async def test_a_newer_day_that_was_left_unwritten_holds_nothing_back(self):
        # Thursday's day waits (the dental system was down). Friday's answer is covered too, but the
        # writing was switched off when its turn came, so Friday's day was left. Switched back on,
        # Thursday's is the newest day FumiSync has to write: it goes in. Only a newer day that IS
        # written, or still will be, holds an older one back.
        visit = await self.visit(MONDAY)
        thursday = await self.covered(visit)
        self.system.verify_errors = [DOWN]
        with self.assertLogs(write_back.logger, "WARNING"):
            self.assertEqual(await self.write(thursday), "later")
        friday = await self.covered(visit, now=at(FRIDAY, 9))
        (await self.chosen()).write_back = False
        await self.db.commit()
        self.assertEqual(await self.write(friday, at(FRIDAY, 9)), "not_written")
        (await self.chosen()).write_back = True
        await self.db.commit()
        self.assertEqual(await self.write(thursday, at(FRIDAY, 10)), "written")
        self.assertEqual(self.system.verified, [(18, THURSDAY)])
        self.assertEqual([(await self.owes(check))[0] for check in (thursday, friday)], [WRITTEN, NOT_WRITTEN])

    async def test_a_dental_system_that_refuses_is_not_asked_again(self):
        for refusal in (RequestRefused("no such PatPlanNum"), NotFound("gone")):
            with self.subTest(refusal=type(refusal).__name__):
                check = await self.covered(await self.visit(MONDAY))
                self.system.verify_errors = [refusal]
                with self.assertLogs(write_back.logger, "WARNING") as logged:
                    self.assertEqual(await self.write(check), "not_written")
                self.assertEqual(await self.owes(check), (NOT_WRITTEN, 18, None, 1, None))
                self.assertEqual(logged.records[0].error_type, type(refusal).__name__)
        self.assertEqual(self.system.verified, [])

    async def test_nothing_about_the_patient_is_logged(self):
        check = await self.covered()
        self.system.verify_errors = [ProviderUnavailable("PatPlanNum 18 of Elephant Dent, member 88877788")]
        with self.assertLogs(write_back.logger, "WARNING") as logged:
            await self.write(check)
        [record] = logged.records
        said = record.getMessage() + " ".join(f"{key}={value}" for key, value in vars(record).items()
                                              if key in ("check_id", "error_type", "tries"))
        for detail in ("Elephant", "88877788", "PatPlanNum 18"):
            self.assertNotIn(detail, said)
            self.assertNotIn(detail, logged.output[0])

    async def test_what_was_switched_off_since_is_left_unwritten(self):
        async def clinic_off():
            clinic = await self.db.get(RegisteredClinics, ident(self.clinic))
            clinic.is_disabled = True

        async def eligibility_off():
            (await self.chosen()).enabled = False

        async def writing_off():
            (await self.chosen()).write_back = False

        async def back_on():
            clinic = await self.db.get(RegisteredClinics, ident(self.clinic))
            chosen = await self.chosen()
            clinic.is_disabled, chosen.enabled, chosen.write_back = False, True, True
        for number, switch in enumerate((clinic_off, eligibility_off, writing_off)):
            with self.subTest(switch.__name__):
                check = await self.covered(await self.visit(FRIDAY, f"{10 + number}:00"))
                await switch()
                await self.db.commit()
                self.assertEqual(await self.write(check), "not_written")
                self.assertEqual(await self.owes(check), (NOT_WRITTEN, 18, None, 1, None))
                await back_on()
                await self.db.commit()
        self.assertEqual(self.system.verified, [])

    async def test_keys_that_cannot_be_used_just_now_are_tried_again(self):
        check = await self.covered()
        with patch.object(write_back, "practice_system_for", MagicMock(side_effect=CredentialsRejected("no keys"))), \
                self.assertLogs(write_back.logger, "WARNING"):
            self.assertEqual(await self.write(check), "later")
        self.assertEqual((await self.owes(check))[:4], (OWED, 18, NOW + timedelta(minutes=5), 1))

    async def test_a_system_that_can_no_longer_be_written_to_is_left(self):
        reads_only = MagicMock(spec=["coverages", "name"])
        for found in (MagicMock(return_value=reads_only), MagicMock(side_effect=LookupError("no adapter"))):
            check = await self.covered(await self.visit(MONDAY))
            with patch.object(write_back, "practice_system_for", found):
                self.assertEqual(await self.write(check), "not_written")
            self.assertEqual((await self.owes(check))[0], NOT_WRITTEN)

    async def test_one_days_trouble_does_not_stop_the_next(self):
        first = await self.covered(await self.visit(FRIDAY, "10:00"))
        self.system.people[14] = person(14, "Giraffe", "Dent", "1980-05-05")
        self.system.plans[14] = [coverage(coverage_id=19, policyholder_id=14, member_id="55566677")]
        second = await self.covered(await self.visit(FRIDAY, "11:00", pat_num=14), now=NOW + timedelta(seconds=1))
        self.system.verify_errors = [DOWN]
        with self.assertLogs(write_back.logger, "WARNING"):
            result = await write_back.write_due(self.db, now=NOW + timedelta(minutes=1))
        self.assertEqual(result, {"later": 1, "written": 1, "more_due": False})
        self.assertEqual((self.system.verified, (await self.owes(first))[0], (await self.owes(second))[0]),
                         ([(19, THURSDAY)], OWED, WRITTEN))


class WritingWhatIsDueTests(WithWriteBack):
    async def three(self) -> list[EligibilityCheck]:
        owed = []
        for number, patient in enumerate((13, 14, 15)):
            self.system.people[patient] = person(patient, "Giraffe", f"Dent{patient}", f"198{number}-05-05")
            self.system.plans[patient] = [coverage(coverage_id=18 + number, policyholder_id=patient,
                                                   member_id=f"5556667{number}")]
            owed.append(await self.covered(await self.visit(FRIDAY, f"{10 + number}:00", pat_num=patient),
                                           now=NOW + timedelta(minutes=number)))
        return owed

    async def test_the_longest_owed_goes_first_and_what_is_left_is_reported(self):
        await self.three()
        later = NOW + timedelta(minutes=10)
        self.assertEqual(await write_back.write_due(self.db, limit=2, now=later), {"written": 2, "more_due": True})
        self.assertEqual(self.system.verified, [(18, THURSDAY), (19, THURSDAY)])
        self.assertEqual(await write_back.write_due(self.db, limit=2, now=later), {"written": 1, "more_due": False})
        self.assertEqual(await write_back.write_due(self.db, now=later), {"more_due": False})

    async def test_only_what_is_due_now_is_written(self):
        await self.three()
        self.assertEqual(await write_back.write_due(self.db, now=NOW + timedelta(minutes=1)), {"written": 2, "more_due": False})
        self.assertEqual([plan for plan, _ in self.system.verified], [18, 19])

    async def test_no_new_write_is_started_once_the_time_is_up(self):
        await self.three()
        over = time.monotonic() - 1
        result = await write_back.write_due(self.db, until=over, now=NOW + timedelta(minutes=10))
        self.assertEqual((result, self.system.verified), ({"more_due": True}, []))
        result = await write_back.write_due(self.db, until=time.monotonic() + 60, now=NOW + timedelta(minutes=10))
        self.assertEqual((result, len(self.system.verified)), ({"written": 3, "more_due": False}, 3))


# ------------------------------------------------------------------ the job and the sweep

class TheJobTests(WithWriteBack):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        @asynccontextmanager
        async def session():
            yield self.db

        self.rung = AsyncMock()
        self.clock = NOW
        for active_patch in (patch.object(checks, "_now", lambda: self.clock),
                             patch.object(write_back, "_now", lambda: self.clock),
                             patch.object(worker, "worker_session", session),
                             patch.object(sweep_worker, "worker_session", session),
                             patch.object(line_queue, "ring_eligibility_checks", self.rung),
                             patch.object(checks.checking, "eligibility_source", lambda: self.insurer)):
            active_patch.start()
            self.addCleanup(active_patch.stop)

    async def test_the_job_writes_the_day_right_after_the_check_that_earned_it(self):
        visit = await self.visit(FRIDAY)
        check = await self.asked_check(visit)
        self.assertEqual(await worker.run_checks(), {"status": "checked", "done": 1, "writes": {"written": 1},
                                                     "more_due": False})
        self.assertEqual((self.system.verified, (await self.owes(check))[0]), ([(18, THURSDAY)], WRITTEN))
        self.rung.assert_not_awaited()

    async def test_the_writes_have_a_turn_of_their_own_when_the_checks_used_theirs_up(self):
        owed = await self.covered()
        await self.asked_check(await self.visit(FRIDAY, "11:00"))        # a check still waiting
        result = await worker.run_checks(budget=0)
        self.assertEqual(result, {"status": "checked", "writes": {"written": 1}, "more_due": True})
        self.assertEqual(((await self.owes(owed))[0], self.insurer.asked[1:]), (WRITTEN, []))

    async def test_the_job_rings_itself_while_days_are_left(self):
        await self.covered(await self.visit(FRIDAY, "10:00"))
        await self.covered(await self.visit(FRIDAY, "11:00"))
        with patch.object(write_back, "BATCH", 1):
            result = await worker.run_checks()
        self.assertEqual((result["writes"], result["more_due"]), ({"written": 1}, True))
        self.rung.assert_awaited_once_with()

    async def test_the_sweep_rings_the_job_while_a_day_is_owed_and_due(self):
        check = await self.covered()
        self.system.verify_errors = [DOWN]
        with self.assertLogs(write_back.logger, "WARNING"):
            await self.write(check)                                       # again at 15:05
        self.clock = NOW + timedelta(minutes=4, seconds=59)
        await sweep_worker._look_after_eligibility()
        self.rung.assert_not_awaited()
        self.clock = NOW + timedelta(minutes=5)
        await sweep_worker._look_after_eligibility()
        self.rung.assert_awaited_once_with()
        await worker.run_checks()
        self.assertEqual((await self.owes(check))[0], WRITTEN)
        await sweep_worker._look_after_eligibility()
        self.rung.assert_awaited_once_with()                              # nothing is owed: nobody is rung


# ------------------------------------------------------------------ Open Dental

class OpenDentalTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_adapter_sets_eligibility_last_verified_on_the_patients_plan(self):
        client = MagicMock()
        client.set_eligibility_verified = AsyncMock(return_value={"InsVerifyNum": 1234, "DateLastVerified": "2026-12-17"})
        self.assertIsNone(await OpenDentalPractice(client).mark_verified(18, date(2026, 12, 17)))
        client.set_eligibility_verified.assert_awaited_once_with(18, "2026-12-17")

    async def test_a_refusal_is_the_callers_to_handle(self):
        client = MagicMock()
        client.set_eligibility_verified = AsyncMock(side_effect=RequestRefused("FKey must be a valid patplan.PatPlanNum"))
        with self.assertRaises(RequestRefused):
            await OpenDentalPractice(client).mark_verified(18, date(2026, 12, 17))

    async def test_the_client_sends_the_documented_request_and_nothing_more(self):
        from app.integrations.practice.opendental.client import openDentalApi
        api = openDentalApi(MagicMock(id=uuid4(), is_disabled=False, clinic_number=3, dso_id=None, dso=None),
                            {"developer_key": "d", "customer_key": "c"})
        api._request = AsyncMock(return_value={})
        await api.set_eligibility_verified("18", "2026-12-17")
        [call] = api._request.await_args_list
        self.assertEqual(call.args, ("PUT", "/insverifies"))
        # Exactly the documented body: the patient's enrolment, the plan's own id as a number, the day.
        self.assertEqual(call.kwargs, {"for_clinic": False, "json": {
            "DateLastVerified": "2026-12-17", "VerifyType": "PatientEnrollment", "FKey": 18}})


# ------------------------------------------------------------------ the switch on the settings page

class TheSwitchTests(WithWriteBack):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bola = Users(id=uuid4(), full_name="Bola", email="bola@clinic.example", password="x")
        self.chi = Users(id=uuid4(), full_name="Chi", email="chi@clinic.example", password="x")
        self.db.add_all([self.bola, self.chi])
        await self.db.flush()
        for user, role in ((self.bola, RoleType.MANAGER), (self.chi, RoleType.STAFF)):
            self.db.add(RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.CLINIC, role=role,
                                       clinic_id=self.clinic.id, is_active=True))
        await self.db.commit()

    async def change(self, by=None, **fields):
        return eligibility_settings_out(**await routes.change_eligibility_settings(
            ident(self.clinic), eligibility_settings_in(**fields), current_user=by or self.bola, db=self.db))

    async def log(self) -> list[tuple]:
        rows = (await self.db.scalars(select(Audit_logs).where(Audit_logs.clinic_id == ident(self.clinic))
                                      .order_by(Audit_logs.created_at))).all()
        return [(row.actor_name, row.action, row.summary) for row in rows]

    async def test_it_is_on_unless_the_clinic_says_otherwise(self):
        page = eligibility_settings_out(**await settings.page(self.db, self.clinic, viewer=self.chi))
        self.assertEqual((page.write_back, page.write_back_available), (True, True))
        await self.db.delete(await self.chosen())                     # a clinic that never switched eligibility on
        await self.db.commit()
        page = await settings.page(self.db, self.clinic, viewer=self.chi)
        self.assertEqual((page["write_back"], page["write_back_available"]), (True, True))

    async def test_a_manager_switches_it_off_and_on_and_the_log_names_the_system(self):
        system = (await settings.page(self.db, self.clinic, viewer=self.bola))["dental_system"]
        off = await self.change(write_back=False)
        self.assertEqual((off.write_back, off.write_back_available, (await self.chosen()).write_back), (False, True, False))
        await self.change(write_back=False)                               # as it is: nothing to log
        on = await self.change(write_back=True, bell=True)
        self.assertEqual((on.write_back, (await self.chosen()).write_back), (True, True))
        self.assertEqual(await self.log(), [
            ("Bola", "eligibility_settings_changed",
             f"Changed the eligibility settings: writing the result to {system} switched off"),
            ("Bola", "eligibility_settings_changed",
             f"Changed the eligibility settings: writing the result to {system} switched on")])

    async def test_staff_do_not_switch_it(self):
        with self.assertRaises(HTTPException) as refused:
            await self.change(by=self.chi, write_back=False)
        self.assertEqual(refused.exception.status_code, 403)
        self.assertTrue((await self.chosen()).write_back)

    async def test_a_system_fumisync_cannot_write_to_shows_it_off_and_cannot_switch_it_on(self):
        with patch.object(settings, "writes_verification", lambda provider: False):
            page = await settings.page(self.db, self.clinic, viewer=self.bola)
            self.assertEqual((page["write_back"], page["write_back_available"]), (False, False))
            with self.assertRaises(Conflict) as refused:
                await self.change(write_back=True)
            self.assertIn("cannot write to", refused.exception.detail)
            await self.change(write_back=False)                           # switching off is always allowed
        self.assertEqual(len(await self.log()), 1)

    async def test_a_day_owed_when_it_is_switched_off_is_not_written(self):
        check = await self.covered()
        await self.change(write_back=False)
        self.assertEqual(await self.write(check), "not_written")
        self.assertEqual(self.system.verified, [])


class ReadinessTests(unittest.TestCase):
    def test_the_app_is_not_ready_without_the_write_back_migration(self):
        self.assertIn("SELECT coverage_ref, write_back, write_due_at, write_tries, written_at FROM eligibility_checks",
                      " ".join(database.REQUIRED_SCHEMA))


if __name__ == "__main__":
    unittest.main()
