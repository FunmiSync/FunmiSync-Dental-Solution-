"""The saved eligibility check (eligibility, step 3): services.eligibility.checks and its worker job.

- FumiSync's own check of a visit: planned once, when the owner's rule says (domain.check_timing).
- Running one: what is read, who is asked, what is kept, and what happens when nobody answers.
- An answer that counts for the same question asked again: no second charge.
- What a person asks for: Check, Check again, Paying themselves, Quick check.
- The worker: the sweep plans and rings, the job asks.

SQLite, a fake dental system, a fake insurer list and a fake insurer. No request leaves this
machine. December 2026: the 17th is a Thursday, the 18th a Friday, the 21st a Monday.
"""
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import importlib
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import inspect as row_state
from sqlalchemy import select, update

from app.domain import check_standing, check_timing
from app.domain import eligibility as rule
from app.domain.eligibility import CoverageLine, InsurerAnswer, Outcome, Person, Rejection, Span
from app.domain.errors import ProviderUnavailable
from app.infrastructure import database, line_queue
from app.infrastructure.workers import appointments as sweep_worker
from app.infrastructure.workers import eligibility as worker
from app.integrations.eligibility.ports import ANSWER_WITHIN, InsurerNotCarried
from app.integrations.practice.ports import InsuranceCarrier
from app.models.entities import Appointments, ClinicEligibility, EligibilityCheck, Patients, RegisteredClinics, Users
from app.services.eligibility import checks, write_back
from app.services.errors import Conflict, NotFound
from clinic_rows import connections
from test_eligibility_insurance import DELTA_CA, METLIFE, NPI, WithAClinic, coverage, person

THURSDAY, FRIDAY, MONDAY = date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 21)
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)   # Thursday afternoon
LONG_AGO = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
MEMBER_ID, BORN = "88877788", "1984-02-29"
NOT_BILLED = {"42", "80", "79"}


def utc(moment: datetime | None) -> datetime | None:
    """SQLite gives times back without their timezone; every one saved is UTC."""
    return moment.replace(tzinfo=timezone.utc) if moment is not None and moment.tzinfo is None else moment


def ident(row):
    """A saved row's id, without reading the row: a rollback inside the code under test leaves
    every row this test holds unreadable until it is loaded again."""
    return row_state(row).identity[0]


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)


def active(*, start: date | None = None, end: date | None = None, reference: str = "ec_active") -> InsurerAnswer:
    spans = (Span(start, end),) if start or end else ()
    return InsurerAnswer(reference=reference, lines=(CoverageLine(rule.ACTIVE, service="35", dental=True),), spans=spans)


MEMBER_NOT_FOUND = InsurerAnswer(reference="ec_75", rejections=(Rejection("75", rule.AT_SUBSCRIBER),))
NOT_ANSWERING = InsurerAnswer(reference="ec_42", rejections=(Rejection("42", rule.AT_PAYER, "R"),))


class FakeInsurer:
    """Stands for the clearinghouse: answers as it was told to, and keeps what it was asked."""
    name = "fake"

    def __init__(self):
        self.asked, self.todays, self.waits = [], [], []
        self.script: list = []     # answers or failures, in order; then the usual one
        self.usual = active()
        self.during = None         # run while the insurer is being asked

    async def ask(self, question, *, today, within=ANSWER_WITHIN):
        self.asked.append(question)
        self.todays.append(today)
        self.waits.append(within)
        if self.during is not None:
            await self.during()
        answer = self.script.pop(0) if self.script else self.usual
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def charged(self, answer):
        return not any(rejection.code in NOT_BILLED for rejection in answer.rejections)


class WithChecks(WithAClinic):
    """A clinic with automatic checks on, one patient (13) with a dental plan of their own, and
    a member of its team."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.insurer = FakeInsurer()
        self.system.plans[13] = [coverage()]
        self.settings = ClinicEligibility(id=uuid4(), clinic_id=self.clinic.id, enabled=True, automatic=True, npi=NPI,
                                          check_hour=7)
        self.ada = Users(id=uuid4(), full_name="Ada", email="ada@clinic.example", password="x")
        self.db.add_all([self.settings, self.ada])
        await self.db.commit()
        self.patients: dict = {}
        self.patient_ids: dict = {}   # each visit's patient, by the visit's id

    async def visit(self, day: date, clock: str = "09:00", *, booked: datetime | None = LONG_AGO, pat_num: int | None = 13,
                    status: str = "Scheduled", clinic: RegisteredClinics | None = None) -> Appointments:
        clinic = clinic or self.clinic
        patient = self.patients.get((clinic.id, pat_num))
        if patient is None:
            patient = Patients(id=uuid4(), FName="Elephant", LName="Dent", Gender="U", phone="555", pat_num=pat_num,
                               contact_id=uuid4().hex, clinic_id=clinic.id)
            self.patients[(clinic.id, pat_num)] = patient
            self.db.add(patient)
        visit = Appointments(id=uuid4(), event_id=uuid4().hex, status=status, start_time=f"{day} {clock}:00",
                             end_time=f"{day} {clock}:30", date=day.isoformat(), calendar_id="calendar",
                             booked_at=booked, clinic_id=clinic.id, pat_id=patient.id)
        self.db.add(visit)
        self.patient_ids[visit.id] = patient.id
        await self.db.commit()
        return visit

    def patient_of(self, visit: Appointments):
        """The patient a visit is for, without reading the row (see ident)."""
        return self.patient_ids[ident(visit)]

    async def move(self, visit: Appointments, day: date, clock: str = "09:00") -> None:
        visit.date, visit.start_time, visit.end_time = day.isoformat(), f"{day} {clock}:00", f"{day} {clock}:30"
        await self.db.commit()

    async def give_to(self, visit: Appointments, pat_num: int) -> None:
        """The visit goes to another patient of the same clinic: a booking that had not reached the
        dental system yet takes the new one (appointment_service.book)."""
        clinic_id = await self.db.scalar(select(Appointments.clinic_id).where(Appointments.id == ident(visit)))
        patient = self.patients.get((clinic_id, pat_num))
        if patient is None:
            patient = Patients(id=uuid4(), FName="Second", LName="Example", Gender="U", phone="556", pat_num=pat_num,
                               contact_id=uuid4().hex, clinic_id=clinic_id)
            self.patients[(clinic_id, pat_num)] = patient
            self.db.add(patient)
            patient_id = patient.id
        else:
            patient_id = ident(patient)
        visit.pat_id = patient_id
        self.patient_ids[ident(visit)] = patient_id
        await self.db.commit()

    async def plan(self, now: datetime = NOW) -> int:
        return await checks.plan(self.db, now=now)

    async def run_check(self, check: EligibilityCheck, now: datetime = NOW) -> str | None:
        return await checks.run(self.db, ident(check), now=now, source=self.insurer)

    async def checks_of(self, visit: Appointments | None = None) -> list[EligibilityCheck]:
        rows = select(EligibilityCheck).order_by(EligibilityCheck.created_at).execution_options(populate_existing=True)
        if visit is not None:
            rows = rows.where(EligibilityCheck.appointment_id == ident(visit))
        return list((await self.db.scalars(rows)).all())

    async def only_check(self, visit: Appointments | None = None) -> EligibilityCheck:
        [check] = await self.checks_of(visit)
        return check

    async def planned_check(self, visit: Appointments, now: datetime = NOW) -> EligibilityCheck:
        """FumiSync's own check of the visit, as the sweep plans it."""
        self.assertEqual(await self.plan(now), 1)
        return await self.only_check(visit)

    async def asked_check(self, visit: Appointments, now: datetime = NOW) -> EligibilityCheck:
        check = await checks.ask(self.db, self.clinic, ident(visit), by=self.ada.id, now=now)
        await self.db.commit()
        return check

    async def another_clinic(self, **settings) -> RegisteredClinics:
        self.others = getattr(self, "others", 0) + 1
        other = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name=f"Harbour {self.others}",
                                  clinic_number=1 + self.others, clinic_timezone="UTC", integrations=connections(),
                                  owner_id=self.clinic.owner_id)
        self.db.add(other)
        await self.db.flush()
        self.db.add(ClinicEligibility(id=uuid4(), clinic_id=other.id, **{"enabled": True, "automatic": True,
                                                                         "npi": NPI, "check_hour": 7, **settings}))
        await self.db.commit()
        return other


class PlanningFumiSyncsOwnChecksTests(WithChecks):
    async def test_a_visit_booked_well_ahead_is_planned_on_the_last_working_day_before_at_the_check_hour(self):
        visit = await self.visit(MONDAY)                    # booked in November
        self.assertEqual(await self.plan(at(THURSDAY, 15)), 0)
        self.assertEqual(await self.plan(at(FRIDAY, 6, 59)), 0)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)  # a Monday's visit: Friday morning
        check = await self.only_check(visit)
        self.assertEqual((check.kind, check.state, check.visit_on, check.asked_by, check.clinic_id),
                         (checks.VISIT, checks.DUE, MONDAY, None, self.clinic.id))
        self.assertEqual(utc(check.due_at), at(FRIDAY, 7))
        self.assertEqual((check.attempts, check.outcome, check.charged), (0, None, False))

    async def test_a_visit_booked_two_days_or_less_ahead_is_planned_at_once(self):
        await self.visit(FRIDAY, booked=NOW - timedelta(minutes=3))
        self.assertEqual(await self.plan(NOW), 1)

    async def test_a_visit_nobody_knows_the_booking_time_of_waits_for_the_last_working_day(self):
        await self.visit(MONDAY, booked=None)
        self.assertEqual(await self.plan(at(THURSDAY, 15)), 0)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)

    async def test_the_hour_is_the_clinics_own_on_its_own_clock(self):
        self.clinic.clinic_timezone, self.settings.check_hour = "America/New_York", 8
        await self.db.commit()
        await self.visit(MONDAY)
        self.assertEqual(await self.plan(at(FRIDAY, 12, 59)), 0)   # 7:59 in New York
        self.assertEqual(await self.plan(at(FRIDAY, 13)), 1)       # 8:00

    async def test_the_clinics_own_day_decides_how_near_a_booking_is(self):
        # Booked at 03:30 UTC on Tuesday the 15th: still Monday evening in New York, three days
        # before Thursday's visit, so it waits for Wednesday morning there.
        self.clinic.clinic_timezone = "America/New_York"
        await self.db.commit()
        await self.visit(THURSDAY, booked=datetime(2026, 12, 15, 3, 30, tzinfo=timezone.utc))
        self.assertEqual(await self.plan(datetime(2026, 12, 15, 3, 35, tzinfo=timezone.utc)), 0)
        self.assertEqual(await self.plan(datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)), 0)   # Tuesday morning there
        self.assertEqual(await self.plan(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)), 1)   # 7:00 Wednesday

    async def test_a_visit_is_planned_once(self):
        visit = await self.visit(FRIDAY)
        self.assertEqual((await self.plan(), await self.plan()), (1, 0))
        check = await self.only_check(visit)
        await self.run_check(check)
        self.assertEqual(await self.plan(NOW + timedelta(hours=3)), 0)   # answered: one check per visit
        self.assertEqual(len(await self.checks_of(visit)), 1)

    async def test_the_database_keeps_fumisyncs_own_check_to_one_per_visit_and_day(self):
        # Two runs planning at the same moment both find the visit unchecked.
        visit = await self.visit(FRIDAY)
        await self.plan()

        def own(day, state=checks.DONE, turn=0):
            return EligibilityCheck(id=uuid4(), clinic_id=self.clinic.id, kind=checks.VISIT, appointment_id=visit.id,
                                    patient_id=self.patient_of(visit), visit_on=day, own_turn=turn, state=state,
                                    outcome="covered" if state == checks.DONE else None,
                                    checked_at=NOW, due_at=NOW, created_at=NOW)

        self.assertFalse(await checks._added(self.db, own(FRIDAY)))             # the same visit and day
        self.assertFalse(await checks._added(self.db, own(MONDAY, checks.DUE)))  # a second one waiting
        self.assertTrue(await checks._added(self.db, own(MONDAY)))              # another day's, settled
        # A check owed again for the same day (the first was undone: check_standing) is the next
        # turn, and two runs planning that one keep one too.
        self.assertTrue(await checks._added(self.db, own(FRIDAY, turn=1)))
        self.assertFalse(await checks._added(self.db, own(FRIDAY, turn=1)))
        await self.db.commit()
        self.assertEqual(sorted((check.visit_on, check.own_turn) for check in await self.checks_of(visit)),
                         [(FRIDAY, 0), (FRIDAY, 1), (MONDAY, 0)])

    async def test_nothing_is_planned_where_checks_are_not_automatic_or_not_on(self):
        for change in ({"automatic": False}, {"enabled": False}):
            with self.subTest(change=change):
                other = await self.another_clinic(**change)
                await self.visit(FRIDAY, clinic=other)
                self.assertEqual(await self.plan(), 0)

    async def test_nothing_is_planned_for_a_clinic_that_never_switched_eligibility_on(self):
        await self.db.delete(self.settings)
        await self.db.commit()
        await self.visit(FRIDAY)
        self.assertEqual(await self.plan(), 0)

    async def test_nothing_is_planned_for_a_clinic_that_is_switched_off(self):
        self.clinic.is_disabled = True
        await self.db.commit()
        await self.visit(FRIDAY)
        self.assertEqual(await self.plan(), 0)

    async def test_nothing_is_planned_for_a_dental_system_insurance_cannot_be_read_from(self):
        await self.visit(FRIDAY)
        with patch.object(checks, "reads_insurance", lambda provider: False):
            self.assertEqual(await self.plan(), 0)

    async def test_only_visits_still_to_come_are_planned(self):
        await self.visit(FRIDAY, status="Broken")                 # cancelled
        await self.visit(FRIDAY, status="Complete")
        await self.visit(THURSDAY, "14:30")                       # under way since half an hour
        await self.visit(date(2026, 12, 16))                      # yesterday's
        await self.visit(date(2026, 12, 29))                      # its check is due on the 28th
        self.assertEqual(await self.plan(), 0)
        later_today = await self.visit(THURSDAY, "16:00")
        self.assertEqual(await self.plan(), 1)
        self.assertEqual((await self.only_check()).appointment_id, later_today.id)

    async def test_a_visit_moved_to_another_day_gets_a_check_for_that_day(self):
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        await self.move(visit, date(2026, 12, 23))                      # Wednesday
        self.assertEqual(await self.plan(at(MONDAY, 12)), 0)            # due on Tuesday morning
        self.assertEqual(await self.plan(at(date(2026, 12, 22), 7)), 1)
        self.assertEqual([check.visit_on for check in await self.checks_of(visit)], [FRIDAY, date(2026, 12, 23)])

    async def test_a_visit_a_person_checked_for_its_day_is_not_checked_again_by_fumisync(self):
        self.settings.automatic = False                      # by hand, at first
        await self.db.commit()
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.asked_check(visit))
        self.settings.automatic = True
        await self.db.commit()
        self.assertEqual(await self.plan(), 0)
        self.assertEqual(len(self.insurer.asked), 1)

    async def test_a_visit_whose_check_still_waits_is_not_planned_again(self):
        # Its check for Friday is waiting for the insurer when the visit moves to Monday: the
        # waiting one is dropped when it is next taken, and only then is Monday's planned.
        visit = await self.visit(FRIDAY)
        self.insurer.script = [NOT_ANSWERING]
        waiting = await self.planned_check(visit)
        self.assertEqual(await self.run_check(waiting), "later")
        await self.move(visit, MONDAY)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 0)
        self.assertEqual(await self.run_check(waiting, at(FRIDAY, 7)), "dropped")
        self.assertEqual(await self.plan(at(FRIDAY, 7, 5)), 1)
        self.assertEqual([(check.visit_on, check.state) for check in await self.checks_of(visit)],
                         [(FRIDAY, checks.DROPPED), (MONDAY, checks.DUE)])

    async def test_a_visit_whose_check_was_dropped_can_be_planned_for_that_day_again(self):
        # Friday's visit moved to Monday while its check waited, then back to Friday.
        visit = await self.visit(FRIDAY)
        self.insurer.script = [NOT_ANSWERING]
        waiting = await self.planned_check(visit)
        await self.run_check(waiting)
        await self.move(visit, MONDAY)
        self.assertEqual(await self.run_check(waiting, NOW + timedelta(minutes=2)), "dropped")
        await self.move(visit, FRIDAY)
        self.assertEqual(await self.plan(NOW + timedelta(minutes=5)), 1)

    async def test_one_clinics_trouble_does_not_stop_the_others(self):
        other = await self.another_clinic()
        await self.visit(FRIDAY)
        await self.visit(FRIDAY, clinic=other)
        real, troubled, fine = checks._plan_clinic, ident(self.clinic), ident(other)

        async def failing(db, clinic_id, *rest):
            if clinic_id == troubled:
                raise RuntimeError("Elephant Dent 88877788")
            return await real(db, clinic_id, *rest)

        with patch.object(checks, "_plan_clinic", failing), self.assertLogs(checks.logger, level="ERROR") as logs:
            self.assertEqual(await self.plan(), 1)
        self.assertEqual((await self.only_check()).clinic_id, fine)
        [record] = logs.records
        self.assertEqual((record.clinic_id, record.error_type), (str(troubled), "RuntimeError"))
        self.assertNotIn("Elephant", logs.output[0])   # the kind of failure only


class RunningACheckTests(WithChecks):
    async def test_a_covered_visit_keeps_the_result_and_who_was_asked(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, saved.reason, saved.whose), (checks.DONE, "covered", rule.COVERED, None))
        self.assertEqual((saved.insurer_name, saved.holder), ("Metlife Dental", "self"))
        self.assertEqual((saved.reference, saved.charged, saved.attempts), ("ec_active", True, 1))
        self.assertEqual((utc(saved.checked_at), utc(saved.first_tried_at)), (NOW, NOW))
        self.assertEqual((saved.due_at, saved.asking_until, saved.counted_from), (None, None, None))
        self.assertEqual(len(saved.fingerprint), 64)
        [question] = self.insurer.asked
        self.assertEqual((question.payer_id, question.npi, question.member_id, question.visit_on),
                         (METLIFE.payer_id, NPI, MEMBER_ID, FRIDAY))
        self.assertEqual(question.reference, str(check.id))          # FumiSync's own id: never a name
        self.assertEqual((self.insurer.todays, self.insurer.waits), ([THURSDAY], [ANSWER_WITHIN]))

    async def test_nothing_of_the_members_details_is_kept(self):
        visit = await self.visit(FRIDAY)
        self.insurer.usual = active(start=date(2026, 1, 1), end=date(2026, 12, 31))
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        kept = " ".join(str(getattr(saved, column.name)) for column in EligibilityCheck.__table__.columns)
        for detail in (MEMBER_ID, BORN, "1984", "Elephant"):
            self.assertNotIn(detail, kept)
        self.assertEqual((saved.starts_on, saved.ends_on), (date(2026, 1, 1), date(2026, 12, 31)))  # the plan's dates only
        self.assertNotIn(MEMBER_ID, saved.fingerprint)

    async def test_the_clinics_own_day_is_today_for_the_insurer(self):
        self.clinic.clinic_timezone = "Pacific/Auckland"    # already Friday there
        await self.db.commit()
        visit = await self.visit(FRIDAY, "16:00")
        await self.run_check(await self.asked_check(visit))
        self.assertEqual(self.insurer.todays, [FRIDAY])

    async def test_no_dental_plan_on_file_is_its_own_result_and_nobody_is_asked(self):
        self.system.plans[13] = [coverage(medical=True)]
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, saved.reason, saved.insurer_name, saved.holder),
                         (checks.DONE, checks.NO_INSURANCE, None, None, None))
        self.assertEqual((self.insurer.asked, saved.charged, saved.fingerprint), ([], False, None))

    async def test_what_a_person_has_to_fix_first_is_saved_and_nobody_is_asked(self):
        self.system.carriers[9] = InsuranceCarrier(9, "Delta Dental", "")
        self.system.plans[13] = [coverage(carrier_name="Delta Dental")]
        self.list.answers = {"Delta Dental": [DELTA_CA]}      # near, never sure: the admin chooses
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.reason, saved.insurer_name), ("to_fix", rule.INSURER_NOT_MATCHED, "Delta Dental"))
        self.assertEqual((self.insurer.asked, saved.fingerprint), ([], None))

    async def test_a_question_sure_to_be_rejected_is_not_sent(self):
        self.system.plans[13] = [coverage(member_id=" ")]
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.reason, saved.whose), ("to_fix", rule.DETAILS_MISSING, rule.PATIENT))
        self.assertEqual((self.insurer.asked, saved.fingerprint, saved.charged), ([], None, False))

    async def test_an_insurers_rejection_is_what_to_fix_and_is_paid_for(self):
        self.insurer.usual = MEMBER_NOT_FOUND
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, saved.reason, saved.whose),
                         (checks.DONE, "to_fix", rule.MEMBER_NOT_FOUND, rule.PATIENT))
        self.assertTrue(saved.charged)
        self.assertIsNotNone(saved.fingerprint)   # the same details asked again would be paid for again

    async def test_a_plan_held_by_someone_else_says_who_and_whose_detail_is_wrong(self):
        self.system.people[14] = person(14, "Giraffe", "Dent", "1980-05-05")
        self.system.plans[13] = [coverage(own_member_id=False, policyholder_id=14, relationship=rule.SPOUSE)]
        self.insurer.usual = MEMBER_NOT_FOUND     # raised about the policyholder
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.holder, saved.whose), ("spouse", rule.POLICYHOLDER))
        [question] = self.insurer.asked
        self.assertEqual((question.policyholder.first_name, question.patient.first_name, question.relationship),
                         ("Giraffe", "Elephant", rule.SPOUSE))

    async def test_the_insurer_is_asked_outside_any_transaction_and_what_was_looked_up_is_kept(self):
        visit = await self.visit(FRIDAY)
        seen = []

        async def during():
            seen.append(self.db.in_transaction())

        self.insurer.during = during
        self.insurer.script = [ProviderUnavailable("no answer in time")]
        self.assertEqual(await self.run_check(await self.planned_check(visit)), "later")
        self.assertEqual(seen, [False])
        self.assertEqual([row.state for row in await self.rows()], ["matched"])   # the clinic's insurer, placed once

    async def test_a_check_is_taken_by_one_worker_only(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        second = []

        async def during():   # another job finds the same check while the insurer is asked
            second.append(await checks.run(self.db, check.id, now=NOW + timedelta(minutes=1), source=self.insurer))

        self.insurer.during = during
        self.assertEqual(await self.run_check(check), "done")
        self.assertEqual((second, len(self.insurer.asked)), ([None], 1))

    async def test_a_slow_workers_answer_is_not_saved_over_the_worker_that_took_the_check_after_it(self):
        # The first worker's insurer took longer than a check is left to one worker: another took
        # the check and is asking. The first one's late answer must not end the check under it.
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)

        async def during():
            await self.db.execute(update(EligibilityCheck).where(EligibilityCheck.id == ident(check))
                                  .values(attempts=2, asking_until=NOW + 2 * checks.ASKING_FOR)
                                  .execution_options(synchronize_session=False))
            await self.db.commit()

        self.insurer.during = during
        with self.assertLogs(checks.logger, level="WARNING"):
            self.assertIsNone(await self.run_check(check))
        left = await self.only_check(visit)
        self.assertEqual((left.state, left.attempts, left.outcome, utc(left.asking_until)),
                         (checks.DUE, 2, None, NOW + 2 * checks.ASKING_FOR))

    async def test_each_check_reads_its_clinic_anew(self):
        # Two checks in one job: the clinic is switched off while the first one's insurer is asked.
        first, second = await self.visit(FRIDAY), await self.visit(FRIDAY, "11:00")
        self.assertEqual(await self.plan(), 2)

        async def during():   # another session's change: this one's copy of the clinic knows nothing of it
            self.insurer.during = None
            await self.db.execute(update(RegisteredClinics).where(RegisteredClinics.id == ident(self.clinic))
                                  .values(is_disabled=True).execution_options(synchronize_session=False))
            await self.db.commit()

        self.insurer.during = during
        result = await checks.run_due(self.db, now=NOW, source=self.insurer)
        self.assertEqual(result, {"done": 1, "dropped": 1, "more_due": False})
        self.assertEqual(len(self.insurer.asked), 1)
        self.assertEqual({(check.state, check.reason) for check in await self.checks_of()},
                         {(checks.DONE, rule.COVERED), (checks.DROPPED, checks.SWITCHED_OFF)})

    async def test_fumisyncs_own_check_does_not_read_a_matched_insurer_from_the_dental_system_again(self):
        # Only a person's check reads the carrier again (they may have just corrected it): a
        # morning of FumiSync's own checks costs the dental system nothing for a known insurer.
        self.system.people[14] = person(14, "Giraffe", "Dent", "1980-05-05")
        self.system.plans[14] = [coverage(coverage_id=19, policyholder_id=14, member_id="55566677")]
        first, second = await self.visit(FRIDAY), await self.visit(FRIDAY, "11:00", pat_num=14)
        self.assertEqual(await self.plan(), 2)
        await self.run_check(await self.only_check(first))
        self.assertIn(("carrier", 9), self.system.asked)         # the first time the clinic's insurer is seen
        self.system.asked.clear()
        await self.run_check(await self.only_check(second))
        self.assertEqual(self.system.asked, [("coverages", 14), ("patient", 14)])
        self.assertEqual((await self.only_check(second)).outcome, "covered")

    async def test_trouble_looking_a_refused_insurer_up_again_is_not_the_checks(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)

        async def during():   # the clearinghouse's insurer list stops answering after the insurer was placed
            self.list.error = ProviderUnavailable("the list is down")

        self.insurer.during = during
        self.insurer.script = [InsurerNotCarried("unknown payer")]
        with self.assertLogs(checks.logger, level="WARNING") as logs, \
                self.assertLogs("app.services.eligibility.checking", level="ERROR"):
            self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, saved.reason), (checks.DONE, "not_checked", rule.INSURER_UNREACHABLE))
        self.assertEqual(logs.records[0].error_type, "ProviderUnavailable")
        self.assertEqual([row.state for row in await self.rows()], ["matched"])   # as it was

    async def test_a_check_whose_worker_died_is_taken_again_after_a_while(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        self.insurer.script = [SystemExit()]          # the job is killed while the insurer is asked
        with self.assertRaises(SystemExit):
            await self.run_check(check)
        await self.db.rollback()
        left = await self.only_check(visit)
        self.assertEqual((left.state, left.attempts, utc(left.asking_until)), (checks.DUE, 1, NOW + checks.ASKING_FOR))
        just_before = NOW + checks.ASKING_FOR - timedelta(seconds=1)
        self.assertFalse(await checks.any_due(self.db, now=just_before))
        self.assertIsNone(await self.run_check(check, just_before))
        self.assertEqual(await self.run_check(check, NOW + checks.ASKING_FOR), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.attempts, utc(saved.first_tried_at)), (2, NOW))   # the first try's time stands

    async def test_a_result_is_not_saved_over_a_check_that_moved_on(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)

        async def during():   # a person says the patient pays themselves while the insurer is asked
            await checks.paying_themselves(self.db, self.clinic, visit.id, by=self.ada.id, now=NOW)
            await self.db.commit()

        self.insurer.during = during
        with self.assertLogs(checks.logger, level="WARNING"):
            self.assertIsNone(await self.run_check(check))
        self.assertEqual([(row.state, row.outcome, row.reason) for row in await self.checks_of(visit)],
                         [(checks.DROPPED, None, checks.PAYS_THEMSELVES), (checks.DONE, checks.SELF_PAY, None)])

    async def test_an_insurer_the_clearinghouse_cannot_reach_is_looked_up_again(self):
        visit = await self.visit(FRIDAY)
        self.insurer.script = [InsurerNotCarried("unknown payer")]
        check = await self.planned_check(visit)
        with self.assertLogs("app.services.eligibility.checking", level="ERROR"):
            self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.reason, saved.charged, saved.fingerprint),
                         ("not_checked", rule.INSURER_UNREACHABLE, False, None))
        self.assertEqual(self.list.queries.count("65978"), 2)   # once to place it, once more after the refusal

    async def test_an_answer_that_is_not_the_insurers_own_word_is_not_kept_to_count_later(self):
        # The clearinghouse answered that it could not reach the insurer: asked anew next time.
        self.insurer.usual = InsurerAnswer(reference="ec_79", rejections=(Rejection("79", rule.AT_PAYER),))
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.run_check(await self.planned_check(visit)), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.reason, saved.reference, saved.charged, saved.fingerprint),
                         ("not_checked", rule.INSURER_UNREACHABLE, "ec_79", False, None))
        self.assertEqual(self.list.queries.count("65978"), 1)   # the insurer itself was named rightly: not searched again

    async def test_a_dental_system_fumisync_cannot_read_insurance_from_is_not_the_clinics_problem(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        with patch.object(checks.insurance, "prepare", AsyncMock(side_effect=LookupError("no adapter"))):
            self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.reason), ("not_checked", rule.REQUEST_PROBLEM))


class WhenNobodyAnswersTests(WithChecks):
    async def waiting(self, visit, *, now=NOW):
        return await self.only_check(visit)

    async def test_an_insurer_not_answering_is_asked_again_sooner_at_first(self):
        visit = await self.visit(FRIDAY)
        self.insurer.script = [NOT_ANSWERING, NOT_ANSWERING, NOT_ANSWERING]
        check = await self.planned_check(visit)
        moment, waits = NOW, []
        for _ in range(3):
            self.assertEqual(await self.run_check(check, moment), "later")
            left = await self.only_check(visit)
            self.assertEqual((left.state, left.outcome, left.reason, left.asking_until),
                             (checks.DUE, "no_answer", rule.INSURER_NOT_ANSWERING, None))
            waits.append(utc(left.due_at) - moment)
            self.assertFalse(await checks.any_due(self.db, now=utc(left.due_at) - timedelta(seconds=1)))
            moment = utc(left.due_at)
        self.assertEqual(waits, [timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=5)])
        self.assertEqual(await self.run_check(check, moment), "done")         # the insurer is back
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.attempts, saved.charged), ("covered", 4, True))
        self.assertEqual((saved.insurer_name, utc(saved.first_tried_at)), ("Metlife Dental", NOW))

    async def test_it_is_never_shown_as_a_problem_with_the_patient_and_is_not_paid_for(self):
        visit = await self.visit(FRIDAY)
        self.insurer.script = [NOT_ANSWERING]
        await self.run_check(await self.planned_check(visit))
        left = await self.only_check(visit)
        self.assertEqual((left.outcome, left.whose, left.charged, left.fingerprint), ("no_answer", None, False, None))
        self.assertEqual((left.insurer_name, left.holder), ("Metlife Dental", "self"))   # the card can say who is silent

    async def test_asking_again_stops_after_eight_hours(self):
        visit = await self.visit(MONDAY, booked=None)
        self.insurer.usual = NOT_ANSWERING
        check = await self.planned_check(visit, at(FRIDAY, 7))
        moment = at(FRIDAY, 7)
        while await self.run_check(check, moment) == "later":
            moment = utc((await self.only_check(visit)).due_at)
            self.assertLessEqual(moment, at(FRIDAY, 15))
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, saved.reason), (checks.DONE, "no_answer", rule.INSURER_NOT_ANSWERING))
        self.assertGreater(utc(saved.checked_at), at(FRIDAY, 14, 30))   # tried through the working day
        self.assertEqual(await self.plan(at(FRIDAY, 16)), 0)            # and FumiSync does not start over by itself

    async def test_asking_again_stops_when_the_visit_starts(self):
        visit = await self.visit(THURSDAY, "15:04", booked=NOW - timedelta(minutes=1))
        self.insurer.usual = NOT_ANSWERING
        check = await self.planned_check(visit)
        self.assertEqual(await self.run_check(check, NOW), "later")                          # again at 15:01
        self.assertEqual(await self.run_check(check, NOW + timedelta(minutes=1)), "later")   # again at 15:03
        self.assertEqual(await self.run_check(check, NOW + timedelta(minutes=3)), "done")    # the next would be 15:08
        self.assertEqual((await self.only_check(visit)).outcome, "no_answer")

    async def test_a_try_put_off_is_not_made_once_eight_hours_have_passed(self):
        # The worker was down: the try put off for a minute comes up after the working day.
        visit = await self.visit(MONDAY, booked=None)
        self.insurer.usual = NOT_ANSWERING
        check = await self.planned_check(visit, at(FRIDAY, 7))
        self.assertEqual(await self.run_check(check, at(FRIDAY, 7)), "later")
        self.system.asked.clear()
        self.assertEqual(await self.run_check(check, at(FRIDAY, 15, 1)), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.state, saved.outcome, saved.reason), (checks.DONE, "no_answer", rule.INSURER_NOT_ANSWERING))
        # The insurer was asked the once, and the dental system was not read again either.
        self.assertEqual((len(self.insurer.asked), self.system.asked, saved.attempts), (1, [], 2))
        self.assertEqual(utc(saved.checked_at), at(FRIDAY, 15, 1))
        self.assertEqual(await self.plan(at(FRIDAY, 16)), 0)     # and FumiSync does not start over by itself

    async def test_a_try_put_off_is_still_made_inside_the_eight_hours(self):
        visit = await self.visit(MONDAY, booked=None)
        self.insurer.script = [NOT_ANSWERING]
        check = await self.planned_check(visit, at(FRIDAY, 7))
        self.assertEqual(await self.run_check(check, at(FRIDAY, 7)), "later")
        self.assertEqual(await self.run_check(check, at(FRIDAY, 15)), "done")     # late, but the last moment in time
        self.assertEqual((len(self.insurer.asked), (await self.only_check(visit)).outcome), (2, "covered"))

    async def test_a_try_put_off_is_not_made_once_the_visit_has_started(self):
        visit = await self.visit(THURSDAY, "15:30", booked=NOW - timedelta(minutes=1))
        self.insurer.usual = NOT_ANSWERING
        check = await self.planned_check(visit)
        self.assertEqual(await self.run_check(check), "later")                           # again at 15:01
        self.assertEqual(await self.run_check(check, at(THURSDAY, 15, 30)), "done")      # the worker is back as it starts
        self.assertEqual((len(self.insurer.asked), (await self.only_check(visit)).outcome), (1, "no_answer"))

    async def test_a_persons_check_that_comes_up_too_late_is_not_asked_again_either(self):
        visit = await self.visit(FRIDAY, "09:00")
        self.insurer.usual = NOT_ANSWERING
        check = await self.asked_check(visit)                                            # Thursday, 15:00
        self.assertEqual(await self.run_check(check), "later")
        self.assertEqual(await self.run_check(check, at(FRIDAY, 9, 5)), "done")          # the patient is in the chair
        saved = await self.only_check(visit)
        self.assertEqual((len(self.insurer.asked), saved.outcome, saved.asked_by), (1, "no_answer", self.ada.id))

    async def test_no_answer_in_time_from_the_clearinghouse_is_asked_again_too(self):
        visit = await self.visit(FRIDAY)
        self.insurer.script = [ProviderUnavailable("timed out")]
        check = await self.planned_check(visit)
        with self.assertLogs("app.services.eligibility.checking", level="WARNING"):
            self.assertEqual(await self.run_check(check), "later")
        left = await self.only_check(visit)
        self.assertEqual((left.outcome, left.reason, left.charged), ("no_answer", rule.CHECK_DELAYED, False))

    async def test_a_dental_system_that_does_not_answer_delays_the_check_and_nobody_is_asked(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        self.system.coverages = AsyncMock(side_effect=ProviderUnavailable("Elephant Dent's chart is unreachable"))
        with self.assertLogs(checks.logger, level="WARNING") as logs:
            self.assertEqual(await self.run_check(check), "later")
        left = await self.only_check(visit)
        self.assertEqual((left.state, left.outcome, left.reason), (checks.DUE, "no_answer", rule.CHECK_DELAYED))
        self.assertEqual(utc(left.due_at), NOW + timedelta(minutes=1))
        self.assertEqual(self.insurer.asked, [])
        self.assertEqual(logs.records[0].error_type, "ProviderUnavailable")
        self.assertNotIn("Elephant", logs.output[0])

    async def test_a_patient_not_in_the_dental_system_yet_is_tried_again(self):
        visit = await self.visit(FRIDAY, pat_num=None)     # a booking still on its way there
        check = await self.planned_check(visit)
        self.assertEqual(await self.run_check(check), "later")
        left = await self.only_check(visit)
        self.assertEqual((left.outcome, left.reason), ("no_answer", rule.CHECK_DELAYED))
        self.assertEqual((self.system.asked, self.insurer.asked), ([], []))

    async def test_a_check_that_breaks_is_tried_again_and_stops_no_other(self):
        visit, other = await self.visit(FRIDAY), await self.visit(FRIDAY, "11:00")
        self.assertEqual(await self.plan(), 2)
        broken = str((await self.only_check(visit)).id)
        real = checks.insurance.prepare
        calls = []

        async def breaking(db, clinic, patient_id, **options):
            calls.append(options["reference"])
            if options["reference"] == broken:
                clinic.clinic_name = "Half-written"      # whatever it had begun is not saved
                raise RuntimeError("Elephant Dent 88877788")
            self.assertEqual(clinic.clinic_name, "Sunrise")
            # The next check reads the clinic's connections, as the real dental systems do: the
            # rollback after the broken one must not have left the clinic unreadable.
            self.assertEqual(clinic.connection("practice").provider, "opendental")
            return await real(db, clinic, patient_id, **options)

        with patch.object(checks.insurance, "prepare", breaking), self.assertLogs(checks.logger, level="ERROR") as logs:
            result = await checks.run_due(self.db, now=NOW, source=self.insurer)
        self.assertEqual(result, {"later": 1, "done": 1, "more_due": False})
        self.assertEqual(calls[0], broken)   # the one that breaks went first
        self.assertEqual(len(calls), 2)
        left = await self.only_check(visit)
        self.assertEqual((left.state, left.reason, utc(left.due_at)), (checks.DUE, rule.CHECK_DELAYED, NOW + timedelta(minutes=1)))
        self.assertEqual((await self.only_check(other)).outcome, "covered")
        [record] = logs.records
        self.assertEqual((record.check_id, record.error_type), (broken, "RuntimeError"))
        self.assertNotIn("Elephant", logs.output[0])
        name = await self.db.scalar(select(RegisteredClinics.clinic_name).where(RegisteredClinics.id == ident(self.clinic)))
        self.assertEqual(name, "Sunrise")


class ChecksNoLongerWantedTests(WithChecks):
    async def dropped(self, visit, reason):
        check = await self.only_check(visit)
        self.assertEqual((check.state, check.reason, check.outcome, check.due_at, check.asking_until),
                         (checks.DROPPED, reason, None, None, None))
        self.assertEqual((self.insurer.asked, self.system.asked), ([], []))   # nothing was read or asked

    async def test_a_clinic_that_switched_eligibility_off_is_not_checked(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        self.settings.enabled = False
        await self.db.commit()
        self.assertEqual(await self.run_check(check), "dropped")
        await self.dropped(visit, checks.SWITCHED_OFF)

    async def test_a_clinic_that_was_switched_off_is_not_checked(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        self.clinic.is_disabled = True
        await self.db.commit()
        self.assertEqual(await self.run_check(check), "dropped")
        await self.dropped(visit, checks.SWITCHED_OFF)

    async def test_fumisyncs_own_check_is_dropped_once_checks_are_by_hand_only(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        self.settings.automatic = False
        await self.db.commit()
        self.assertEqual(await self.run_check(check), "dropped")
        await self.dropped(visit, checks.BY_HAND)

    async def test_a_persons_check_still_runs_when_checks_are_by_hand_only(self):
        self.settings.automatic = False
        await self.db.commit()
        visit = await self.visit(FRIDAY)
        self.assertEqual(await self.run_check(await self.asked_check(visit)), "done")
        self.assertEqual((await self.only_check(visit)).outcome, "covered")

    async def test_a_cancelled_visit_is_not_checked(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        visit.status = "Broken"
        await self.db.commit()
        self.assertEqual(await self.run_check(check), "dropped")
        await self.dropped(visit, checks.VISIT_OFF)

    async def test_fumisyncs_own_check_does_not_follow_a_visit_to_another_day(self):
        visit = await self.visit(FRIDAY)
        check = await self.planned_check(visit)
        await self.move(visit, date(2026, 12, 30))      # weeks away: checked the day before, not today
        self.assertEqual(await self.run_check(check), "dropped")
        await self.dropped(visit, checks.VISIT_MOVED)

    async def test_a_persons_check_follows_the_visit_to_its_new_day(self):
        visit = await self.visit(FRIDAY)
        check = await self.asked_check(visit)
        await self.move(visit, MONDAY)
        self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.visit_on, saved.outcome), (MONDAY, "covered"))
        self.assertEqual(self.insurer.asked[0].visit_on, MONDAY)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 0)     # Monday's visit has its check

    async def test_fumisyncs_own_check_is_never_asked_once_the_visit_has_started(self):
        # Planned in time; the worker was down until the patient was in the chair.
        visit = await self.visit(THURSDAY, "15:30", booked=NOW - timedelta(minutes=1))
        check = await self.planned_check(visit)
        self.assertEqual(await self.run_check(check, at(THURSDAY, 15, 30)), "dropped")
        await self.dropped(visit, checks.VISIT_STARTED)
        self.assertEqual(await self.plan(at(THURSDAY, 15, 31)), 0)     # and it is not planned again

    async def test_a_persons_check_is_asked_even_once_the_visit_has_started(self):
        visit = await self.visit(THURSDAY, "14:00")     # the patient is in the chair, and someone presses Check
        self.assertEqual(await self.run_check(await self.asked_check(visit)), "done")
        self.assertEqual((len(self.insurer.asked), (await self.only_check(visit)).outcome), (1, "covered"))


class AVisitGivenToAnotherPatientTests(WithChecks):
    """A booking that had not reached the dental system yet can take another patient
    (appointment_service.book). What an insurer said of the first patient says nothing of the
    second (review, 2026-12-19)."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.system.people[14] = person(14, "Second", "Example", "1990-03-03")
        self.system.plans[14] = [coverage(coverage_id=19, policyholder_id=14, member_id="55566677")]

    def members_asked(self) -> list[str]:
        return [question.member_id for question in self.insurer.asked]

    async def test_a_check_is_about_the_patient_the_visit_is_for(self):
        first, second, third = (await self.visit(FRIDAY, "09:00"), await self.visit(FRIDAY, "10:00", pat_num=14),
                                await self.visit(FRIDAY, "11:00"))
        asked = await self.asked_check(second)
        said = await checks.paying_themselves(self.db, self.clinic, ident(third), by=self.ada.id, now=NOW)
        await self.db.commit()
        self.assertEqual(await self.plan(), 1)      # FumiSync's own, for the first
        own = await self.only_check(first)
        self.assertEqual([check.patient_id for check in (own, asked, said)],
                         [self.patient_of(first), self.patient_of(second), self.patient_of(third)])
        self.assertNotEqual(self.patient_of(first), self.patient_of(second))

    async def test_the_new_patient_is_owed_a_check_of_their_own(self):
        visit = await self.visit(FRIDAY)
        first_patient = self.patient_of(visit)
        await self.run_check(await self.planned_check(visit))             # the first patient: covered
        later = NOW + timedelta(hours=1)
        self.assertEqual(await self.plan(later), 0)                       # one check per visit
        await self.give_to(visit, 14)
        self.assertEqual(await self.plan(later), 1)                       # the second was never asked about
        earlier, own = await self.checks_of(visit)
        self.assertEqual([(check.patient_id, check.state, check.outcome) for check in (earlier, own)],
                         [(first_patient, checks.DONE, "covered"), (self.patient_of(visit), checks.DUE, None)])
        self.assertEqual(await self.run_check(own, later), "done")
        self.assertEqual(self.members_asked(), [MEMBER_ID, "55566677"])   # each of them, once
        self.assertEqual(await self.plan(later + timedelta(hours=1)), 0)

    async def test_the_new_patients_check_is_their_first_and_takes_their_own_recent_answer(self):
        # The second patient was Quick-checked this afternoon, then took over a visit whose first
        # patient had been checked. For the second patient the visit has had no answer yet: the
        # owner's rule holds, and their own answer of an hour ago is not paid for again.
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))             # the first patient: covered
        quick = await checks.quick_check(self.db, self.clinic, 14, name="Second Example", by=self.ada.id, now=NOW)
        await self.db.commit()
        await self.run_check(quick)                                       # the second: covered, asked about today
        await self.give_to(visit, 14)
        later = NOW + timedelta(hours=1)
        self.assertEqual(await self.plan(later), 1)
        await self.run_check((await self.checks_of(visit))[1], later)
        own = (await self.checks_of(visit))[1]
        self.assertEqual((own.outcome, own.counted_from, own.charged), ("covered", ident(quick), False))
        self.assertEqual(self.members_asked(), [MEMBER_ID, "55566677"])   # nobody was asked a third time

    async def test_fumisyncs_own_check_still_waiting_is_dropped_and_the_new_patient_gets_theirs(self):
        visit = await self.visit(FRIDAY)
        own = await self.planned_check(visit)
        await self.give_to(visit, 14)
        self.assertEqual(await self.run_check(own), "dropped")
        dropped = await self.only_check(visit)
        self.assertEqual((dropped.reason, self.insurer.asked), (checks.PATIENT_CHANGED, []))   # nobody was asked
        self.assertEqual(await self.plan(), 1)
        [theirs] = [check for check in await self.checks_of(visit) if check.state == checks.DUE]
        self.assertEqual(theirs.patient_id, self.patient_of(visit))
        self.assertEqual(await self.run_check(theirs), "done")
        self.assertEqual(self.members_asked(), ["55566677"])

    async def test_a_persons_check_still_waiting_asks_about_who_the_visit_is_for_now(self):
        visit = await self.visit(FRIDAY)
        check = await self.asked_check(visit)
        await self.give_to(visit, 14)
        self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.patient_id, self.members_asked()), (self.patient_of(visit), ["55566677"]))

    async def test_a_waiting_check_a_person_takes_over_is_about_who_the_visit_is_for_now(self):
        visit = await self.visit(FRIDAY)
        own = await self.planned_check(visit)
        await self.give_to(visit, 14)
        theirs = await self.asked_check(visit)      # "Check", pressed before FumiSync's own was asked
        self.assertEqual((ident(theirs), theirs.patient_id), (ident(own), self.patient_of(visit)))
        self.assertEqual(await self.run_check(theirs), "done")
        self.assertEqual(self.members_asked(), ["55566677"])

    async def test_given_back_to_the_first_patient_their_answer_stands_again(self):
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        await self.give_to(visit, 14)
        await self.give_to(visit, 13)
        self.assertEqual(await self.plan(NOW + timedelta(hours=1)), 0)    # they were checked for this day already
        self.assertEqual(self.members_asked(), [MEMBER_ID])

    async def test_paying_themselves_was_said_of_the_first_patient_only(self):
        visit = await self.visit(FRIDAY)
        await checks.paying_themselves(self.db, self.clinic, ident(visit), by=self.ada.id, now=NOW)
        await self.db.commit()
        self.assertEqual(await self.plan(), 0)
        await self.give_to(visit, 14)
        self.assertEqual(await self.plan(), 1)

    async def test_the_database_keeps_fumisyncs_own_check_to_one_per_patient_of_a_visit(self):
        visit = await self.visit(FRIDAY)
        first_patient = self.patient_of(visit)
        await self.plan()
        await self.give_to(visit, 14)

        def own(patient_id):
            return EligibilityCheck(id=uuid4(), clinic_id=self.clinic.id, kind=checks.VISIT, appointment_id=ident(visit),
                                    patient_id=patient_id, visit_on=FRIDAY, state=checks.DONE, outcome="covered",
                                    checked_at=NOW, created_at=NOW)

        self.assertFalse(await checks._added(self.db, own(first_patient)))         # the first patient has theirs
        self.assertTrue(await checks._added(self.db, own(self.patient_of(visit))))  # the second gets their own
        self.assertFalse(await checks._added(self.db, own(self.patient_of(visit))))  # and only one


class AVisitThatMovedTests(WithChecks):
    """A visit that was checked and then moved: what the page shows as needing a check is what
    FumiSync plans, and what it plans asks the insurer (domain.check_standing; review, 2026-12-19)."""

    async def stands(self, visit, day) -> check_standing.Standing:
        return check_standing.standing(await self.checks_of(visit), patient_id=self.patient_of(visit), day=day)

    async def test_a_moved_visit_is_asked_about_its_new_day(self):
        # Found covered for Friday, then moved to Monday: the page calls it "not checked for its
        # new day". Its new check comes due the next morning, inside two days of Thursday's
        # answer. Counting that answer would make the visit covered again from the very answer
        # the page had set aside, with no question about Monday.
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        await self.move(visit, MONDAY)
        found = await self.stands(visit, MONDAY)
        self.assertEqual((found.check, found.earlier.visit_on, found.owed), (None, FRIDAY, True))
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        self.assertEqual(await self.run_check((await self.checks_of(visit))[1], at(FRIDAY, 7)), "done")
        first, again = await self.checks_of(visit)
        self.assertEqual((again.visit_on, again.outcome, again.counted_from, again.charged), (MONDAY, "covered", None, True))
        self.assertEqual(utc(again.checked_at), at(FRIDAY, 7))
        self.assertIsNotNone(again.fingerprint)                 # the insurer's own word about Monday
        self.assertEqual(len(self.insurer.asked), 2)
        self.assertEqual((await self.stands(visit, MONDAY)).check.id, again.id)
        self.assertEqual(await self.plan(at(FRIDAY, 7, 5)), 0)

    async def test_a_moved_visit_inside_the_insurers_own_dates_is_not_asked_about_again(self):
        # "Active until the 31st" was the answer for Friday: it says Monday too.
        self.insurer.usual = active(end=date(2026, 12, 31))
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        await self.move(visit, MONDAY)
        found = await self.stands(visit, MONDAY)
        self.assertEqual((found.finding.outcome, found.owed), (Outcome.COVERED, False))
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 0)
        self.assertEqual((len(await self.checks_of(visit)), len(self.insurer.asked)), (1, 1))

    async def test_a_moved_visit_past_the_insurers_end_date_is_not_paid_for_twice(self):
        # "Active until Friday" was the answer for Friday. Moved to Monday, the insurer's own date
        # says it is not covered: the new day's check takes that, and asks nobody again so soon.
        self.insurer.usual = active(end=FRIDAY)
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        await self.move(visit, MONDAY)
        self.assertTrue((await self.stands(visit, MONDAY)).needs_fixing)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        await self.run_check((await self.checks_of(visit))[1], at(FRIDAY, 7))
        first, again = await self.checks_of(visit)
        self.assertEqual((again.visit_on, again.outcome, again.reason, again.counted_from, again.charged),
                         (MONDAY, "not_covered", rule.COVERAGE_ENDS, first.id, False))
        self.assertEqual(len(self.insurer.asked), 1)

    async def test_moved_away_and_back_the_visit_keeps_the_answer_it_had_for_the_day(self):
        # Checked for Friday, moved to Monday and checked there, then moved back to Friday. The
        # page read only the newest check (Monday's) and promised a check of Friday, while the
        # planning saw Friday's check and made none: unchecked for good. Both read the visit by
        # one rule now: Friday's answer stands, and nothing more is owed.
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        await self.move(visit, MONDAY)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        await self.run_check((await self.checks_of(visit))[1], at(FRIDAY, 7))
        await self.move(visit, FRIDAY, "16:00")
        fridays, mondays = await self.checks_of(visit)
        found = await self.stands(visit, FRIDAY)
        self.assertEqual((found.check.id, found.finding.outcome, found.owed), (fridays.id, Outcome.COVERED, False))
        self.assertEqual(await self.plan(at(FRIDAY, 7, 5)), 0)
        self.assertEqual((len(await self.checks_of(visit)), len(self.insurer.asked)), (2, 2))

    async def test_a_problem_undone_while_the_visit_was_away_is_checked_again_when_it_comes_back(self):
        # Friday: member not found. The front desk corrects the member ID, the visit moves to
        # Monday and is found covered there. Back on Friday, the old problem is no longer known to
        # be there and nobody asked about Friday since: FumiSync makes a new check of its own for
        # the day it already made one for, and asks the insurer.
        self.insurer.script = [MEMBER_NOT_FOUND]
        visit = await self.visit(FRIDAY, "16:00")
        await self.run_check(await self.planned_check(visit))
        self.system.plans[13] = [coverage(member_id="88877789")]
        await self.move(visit, MONDAY)
        self.assertTrue((await self.stands(visit, MONDAY)).needs_fixing)       # still shown as to fix
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        await self.run_check((await self.checks_of(visit))[1], at(FRIDAY, 7))
        self.assertEqual([check.outcome for check in await self.checks_of(visit)], ["to_fix", "covered"])
        await self.move(visit, FRIDAY, "16:00")
        found = await self.stands(visit, FRIDAY)
        self.assertEqual((found.check, found.earlier.visit_on, found.owed), (None, MONDAY, True))
        self.assertEqual(await self.plan(at(FRIDAY, 7, 5)), 1)
        self.assertEqual(await self.plan(at(FRIDAY, 7, 6)), 0)                 # once
        again = (await self.checks_of(visit))[2]
        self.assertEqual([(check.visit_on, check.own_turn, check.state) for check in await self.checks_of(visit)],
                         [(FRIDAY, 0, checks.DONE), (MONDAY, 0, checks.DONE), (FRIDAY, 1, checks.DUE)])
        self.assertEqual(await self.run_check(again, at(FRIDAY, 7, 6)), "done")
        again = (await self.checks_of(visit))[2]
        self.assertEqual((again.outcome, again.counted_from, again.charged, len(self.insurer.asked)),
                         ("covered", None, True, 3))
        found = await self.stands(visit, FRIDAY)
        self.assertEqual((found.check.id, found.owed), (again.id, False))
        self.assertEqual(await self.plan(at(FRIDAY, 7, 10)), 0)

    async def test_a_problem_found_while_the_visit_was_away_is_still_its_problem_back_on_its_day(self):
        visit = await self.visit(FRIDAY, "16:00")
        await self.run_check(await self.planned_check(visit))                  # Friday: covered
        self.system.plans[13] = [coverage(member_id="88877789")]               # someone mistypes the member ID
        self.insurer.usual = MEMBER_NOT_FOUND
        await self.move(visit, MONDAY)
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        await self.run_check((await self.checks_of(visit))[1], at(FRIDAY, 7))
        await self.move(visit, FRIDAY, "16:00")
        found = await self.stands(visit, FRIDAY)
        self.assertEqual((found.check.visit_on, found.needs_fixing, found.owed), (MONDAY, True, False))
        self.assertEqual(await self.plan(at(FRIDAY, 7, 5)), 0)                 # theirs to fix, then Check again

    async def test_a_visit_with_no_answer_of_its_own_still_takes_a_recent_one(self):
        # The owner's rule (2026-12-15) stays for a visit's first check: the same patient's other
        # visit, answered this afternoon, is not paid for again an hour later.
        first = await self.visit(FRIDAY, "09:00")
        await self.run_check(await self.planned_check(first))
        second = await self.visit(MONDAY, "09:00", booked=NOW + timedelta(hours=1))
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 1)
        await self.run_check(await self.only_check(second), at(FRIDAY, 7))
        saved = await self.only_check(second)
        self.assertEqual((saved.outcome, saved.counted_from, saved.charged, len(self.insurer.asked)),
                         ("covered", (await self.only_check(first)).id, False, 1))


class AnAnswerThatCountsTests(WithChecks):
    """A Quick check before the visit was booked, or the same patient's other visit: inside two
    days the insurer is not asked, or paid, again."""

    def typed(self, **changes) -> checks.Typed:
        base = dict(payer_id=METLIFE.payer_id, insurer="MetLife", member_id=MEMBER_ID,
                    patient=Person("Elephant", "Dent", date(1984, 2, 29)))
        return checks.Typed(**{**base, **changes})

    async def quick(self, now=NOW, **changes) -> EligibilityCheck:
        check = await checks.quick_check_typed(self.db, self.clinic, self.typed(**changes), by=self.ada.id, now=now,
                                               source=self.insurer)
        await self.db.commit()
        return check

    async def test_a_quick_check_counts_as_the_check_of_a_visit_booked_afterwards(self):
        quick = await self.quick(NOW)
        visit = await self.visit(FRIDAY, booked=NOW + timedelta(hours=1))
        check = await self.planned_check(visit, NOW + timedelta(hours=1))
        self.assertEqual(await self.run_check(check, NOW + timedelta(hours=1)), "done")
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.counted_from, saved.charged), ("covered", quick.id, False))
        self.assertEqual(utc(saved.checked_at), NOW)                    # when the insurer said so
        self.assertEqual((saved.reference, saved.fingerprint), (None, None))
        self.assertEqual((saved.insurer_name, saved.holder), ("Metlife Dental", "self"))   # as the dental system has it
        self.assertEqual(len(self.insurer.asked), 1)                    # the Quick check's only

    async def test_it_is_read_again_for_the_visits_own_day(self):
        # Covered when asked on Wednesday the 30th, in a plan that ends on the 31st: Friday's
        # visit, January the 1st, is not covered, and the reason says so.
        wednesday = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
        self.insurer.usual = active(start=date(2026, 1, 1), end=date(2026, 12, 31))
        self.assertEqual((await self.quick(wednesday)).outcome, "covered")
        visit = await self.visit(date(2027, 1, 1), booked=wednesday + timedelta(hours=1))
        await self.run_check(await self.planned_check(visit, wednesday + timedelta(hours=1)), wednesday + timedelta(hours=1))
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.reason, saved.ends_on), ("not_covered", rule.COVERAGE_ENDS, date(2026, 12, 31)))
        self.assertEqual(len(self.insurer.asked), 1)

    async def test_a_rejection_counts_too_so_the_same_details_are_not_paid_for_twice(self):
        self.insurer.usual = MEMBER_NOT_FOUND
        await self.quick(NOW)
        visit = await self.visit(FRIDAY, booked=NOW)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.reason, saved.whose, saved.charged),
                         ("to_fix", rule.MEMBER_NOT_FOUND, rule.PATIENT, False))
        self.assertEqual(len(self.insurer.asked), 1)

    async def test_an_answer_older_than_two_days_does_not_count(self):
        await self.quick(NOW - timedelta(days=2, minutes=1))
        visit = await self.visit(FRIDAY, booked=NOW)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.counted_from, saved.charged, len(self.insurer.asked)), (None, True, 2))

    async def test_an_answer_exactly_two_days_old_still_counts(self):
        quick = await self.quick(NOW - timedelta(days=2))
        visit = await self.visit(FRIDAY, booked=NOW)
        await self.run_check(await self.planned_check(visit))
        self.assertEqual((await self.only_check(visit)).counted_from, quick.id)

    async def test_the_newest_answer_is_the_one_counted(self):
        self.insurer.script = [MEMBER_NOT_FOUND]
        await self.quick(NOW - timedelta(hours=5))
        newest = await self.quick(NOW - timedelta(hours=1))       # asked again: covered
        visit = await self.visit(FRIDAY, booked=NOW)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.counted_from), ("covered", newest.id))

    async def test_a_persons_check_always_asks_the_insurer(self):
        await self.quick(NOW)
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.asked_check(visit, NOW + timedelta(minutes=5)), NOW + timedelta(minutes=5))
        saved = await self.only_check(visit)
        self.assertEqual((saved.counted_from, saved.charged, len(self.insurer.asked)), (None, True, 2))

    async def test_someone_elses_answer_never_counts(self):
        visit = await self.visit(FRIDAY, booked=NOW)
        for changes in ({"member_id": "11122233"}, {"member_id": "888-777-88"},
                        {"patient": Person("Elephant", "Dent", date(1984, 3, 1))},
                        {"patient": Person("Zebra", "Dent", date(1984, 2, 29))}, {"payer_id": "62308"}):
            with self.subTest(changes=changes):
                await self.quick(NOW, **changes)
        await self.run_check(await self.planned_check(visit))
        self.assertIsNone((await self.only_check(visit)).counted_from)

    async def test_the_same_person_typed_a_little_differently_is_the_same_question(self):
        quick = await self.quick(NOW, member_id=" 88877788 ", patient=Person("ELEPHANT ", "dent", date(1984, 2, 29)))
        visit = await self.visit(FRIDAY, booked=NOW)
        await self.run_check(await self.planned_check(visit))
        self.assertEqual((await self.only_check(visit)).counted_from, quick.id)

    async def test_another_clinics_answer_never_counts(self):
        other = await self.another_clinic()
        with patch.object(checks, "practice_provider", lambda clinic: "opendental"):
            theirs = await checks.quick_check_typed(self.db, other, self.typed(), by=self.ada.id, now=NOW, source=self.insurer)
        await self.db.commit()
        self.assertIsNotNone(theirs.fingerprint)
        visit = await self.visit(FRIDAY, booked=NOW)
        await self.run_check(await self.planned_check(visit))
        self.assertIsNone((await self.only_check(visit)).counted_from)

    async def test_nobody_answering_is_not_an_answer_to_count(self):
        self.insurer.script = [NOT_ANSWERING]
        silent = await self.quick(NOW)
        self.assertEqual((silent.outcome, silent.fingerprint), ("no_answer", None))
        visit = await self.visit(FRIDAY, booked=NOW)
        await self.run_check(await self.planned_check(visit))
        saved = await self.only_check(visit)
        self.assertEqual((saved.outcome, saved.counted_from, saved.charged), ("covered", None, True))

    async def test_an_answer_counted_once_does_not_stretch_the_two_days(self):
        # Monday's answer counts for Tuesday's visit. Thursday's visit is three days after the
        # answer: the insurer is asked, though Tuesday's check is only two days old.
        monday, tuesday = date(2026, 12, 14), date(2026, 12, 15)
        first = await self.visit(tuesday, booked=at(monday, 9))
        await self.run_check(await self.planned_check(first, at(monday, 9)), at(monday, 9))
        second = await self.visit(date(2026, 12, 16), booked=at(tuesday, 8))
        self.assertEqual(await self.plan(at(tuesday, 8)), 1)
        await self.run_check(await self.only_check(second), at(tuesday, 8))
        self.assertEqual((await self.only_check(second)).counted_from, (await self.only_check(first)).id)
        third = await self.visit(THURSDAY, booked=at(tuesday, 8))
        self.assertEqual(await self.plan(at(THURSDAY, 8)), 1)
        await self.run_check(await self.only_check(third), at(THURSDAY, 8))
        saved = await self.only_check(third)
        self.assertEqual((saved.counted_from, saved.charged, len(self.insurer.asked)), (None, True, 2))


class WhatAPersonAsksForTests(WithChecks):
    async def test_check_makes_a_check_that_is_due_now_and_theirs(self):
        visit = await self.visit(MONDAY)                 # FumiSync's own would wait for Friday
        check = await self.asked_check(visit)
        self.assertEqual((check.kind, check.state, check.visit_on, check.asked_by), (checks.VISIT, checks.DUE, MONDAY, self.ada.id))
        self.assertEqual(utc(check.due_at), NOW)
        self.assertTrue(await checks.any_due(self.db, now=NOW))

    async def test_a_persons_check_reads_the_insurer_again_from_the_dental_system(self):
        # They may have just corrected the carrier there: only reading it shows the correction.
        visit = await self.visit(FRIDAY)
        await self.run_check(await self.planned_check(visit))
        self.system.asked.clear()
        await self.run_check(await self.asked_check(visit, NOW + timedelta(minutes=9)), NOW + timedelta(minutes=9))
        self.assertIn(("carrier", 9), self.system.asked)
        self.assertEqual([check.outcome for check in await self.checks_of(visit)], ["covered", "covered"])
        self.assertEqual(len(self.insurer.asked), 2)     # Check again is paid for: a person asked

    async def test_pressing_check_twice_is_one_check(self):
        visit = await self.visit(FRIDAY)
        first = await self.asked_check(visit)
        second = await self.asked_check(visit, NOW + timedelta(seconds=2))
        self.assertEqual(first.id, second.id)
        self.assertEqual(len(await self.checks_of(visit)), 1)
        self.assertEqual(utc(second.due_at), NOW)        # never moved later

    async def test_two_presses_at_the_same_moment_keep_one_check(self):
        visit = await self.visit(FRIDAY)
        real, found = checks._waiting, []

        async def unseen_at_first(db, appointment_id):
            found.append(await real(db, appointment_id))
            if len(found) == 1:   # the other press saves its check right after this one looked
                db.add(EligibilityCheck(id=uuid4(), clinic_id=self.clinic.id, kind=checks.VISIT,
                                        appointment_id=appointment_id, patient_id=self.patient_of(visit),
                                        visit_on=FRIDAY, asked_by=self.ada.id, state=checks.DUE, due_at=NOW,
                                        created_at=NOW))
                await db.flush()
            return found[-1]

        with patch.object(checks, "_waiting", unseen_at_first):
            check = await self.asked_check(visit)
        self.assertEqual(found[0], None)
        self.assertEqual([row.id for row in await self.checks_of(visit)], [check.id])

    async def test_check_takes_over_fumisyncs_own_check_that_is_waiting_for_the_insurer(self):
        visit = await self.visit(FRIDAY)
        self.insurer.script = [NOT_ANSWERING, NOT_ANSWERING]
        own = await self.planned_check(visit)
        await self.run_check(own)
        await self.run_check(own, NOW + timedelta(minutes=1))            # next try in two minutes
        taken = await self.asked_check(visit, NOW + timedelta(minutes=2))
        self.assertEqual((taken.id, taken.asked_by), (own.id, self.ada.id))
        self.assertEqual(utc(taken.due_at), NOW + timedelta(minutes=2))   # asked at once, not at its next try
        self.assertEqual(await self.run_check(taken, NOW + timedelta(minutes=2)), "done")
        self.assertEqual(len(await self.checks_of(visit)), 1)

    async def test_check_is_refused_where_there_is_nothing_to_check(self):
        visit = await self.visit(FRIDAY)
        cancelled, past = await self.visit(FRIDAY, status="Broken"), await self.visit(date(2026, 12, 16))
        other = await self.another_clinic()
        theirs = await self.visit(FRIDAY, clinic=other)
        for appointment_id, refusal in ((uuid4(), NotFound), (theirs.id, NotFound), (cancelled.id, Conflict),
                                        (past.id, Conflict)):
            with self.subTest(refusal=refusal), self.assertRaises(refusal):
                await checks.ask(self.db, self.clinic, appointment_id, by=self.ada.id, now=NOW)
        self.settings.enabled = False
        await self.db.commit()
        with self.assertRaises(Conflict) as refused:
            await checks.ask(self.db, self.clinic, visit.id, by=self.ada.id, now=NOW)
        self.assertEqual(refused.exception.detail, checks.NOT_ON)
        self.assertEqual(await self.checks_of(), [])

    async def test_a_visit_earlier_today_can_still_be_checked(self):
        visit = await self.visit(THURSDAY, "09:00")
        self.assertEqual(await self.run_check(await self.asked_check(visit)), "done")

    async def test_paying_themselves_is_kept_and_fumisync_checks_that_visit_no_more(self):
        visit = await self.visit(FRIDAY)
        self.insurer.usual = MEMBER_NOT_FOUND
        await self.run_check(await self.planned_check(visit))
        said = await checks.paying_themselves(self.db, self.clinic, visit.id, by=self.ada.id, now=NOW + timedelta(minutes=30))
        await self.db.commit()
        self.assertEqual((said.kind, said.state, said.outcome, said.asked_by, said.visit_on, said.charged),
                         (checks.VISIT, checks.DONE, checks.SELF_PAY, self.ada.id, FRIDAY, False))
        self.assertEqual(utc(said.checked_at), NOW + timedelta(minutes=30))
        await self.move(visit, date(2026, 12, 23))
        self.assertEqual(await self.plan(at(date(2026, 12, 22), 7)), 0)   # wherever it moves
        self.assertEqual(len(self.insurer.asked), 1)

    async def test_paying_themselves_before_any_check_stops_fumisyncs_own(self):
        visit = await self.visit(MONDAY)
        await checks.paying_themselves(self.db, self.clinic, visit.id, by=self.ada.id, now=NOW)
        await self.db.commit()
        self.assertEqual(await self.plan(at(FRIDAY, 7)), 0)

    async def test_paying_themselves_drops_a_check_still_waiting(self):
        visit = await self.visit(FRIDAY)
        self.insurer.script = [NOT_ANSWERING]
        waiting = await self.planned_check(visit)
        await self.run_check(waiting)
        await checks.paying_themselves(self.db, self.clinic, visit.id, by=self.ada.id, now=NOW + timedelta(seconds=30))
        await self.db.commit()
        self.assertEqual([(row.state, row.outcome, row.reason) for row in await self.checks_of(visit)],
                         [(checks.DROPPED, None, checks.PAYS_THEMSELVES), (checks.DONE, checks.SELF_PAY, None)])
        self.assertFalse(await checks.any_due(self.db, now=NOW + timedelta(hours=1)))

    async def test_a_persons_check_after_paying_themselves_lets_fumisync_check_again(self):
        # They have insurance after all: a person checked, so the visit is checked like any other.
        visit = await self.visit(FRIDAY)
        await checks.paying_themselves(self.db, self.clinic, visit.id, by=self.ada.id, now=NOW)
        await self.db.commit()
        later = NOW + timedelta(minutes=10)
        await self.run_check(await self.asked_check(visit, later), later)
        await self.move(visit, date(2026, 12, 23))
        self.assertEqual(await self.plan(at(date(2026, 12, 22), 7)), 1)

    async def test_paying_themselves_needs_a_visit_of_this_clinic(self):
        other = await self.another_clinic()
        theirs = await self.visit(FRIDAY, clinic=other)
        for appointment_id in (uuid4(), theirs.id):
            with self.assertRaises(NotFound):
                await checks.paying_themselves(self.db, self.clinic, appointment_id, by=self.ada.id, now=NOW)

    async def test_a_quick_check_of_someone_in_the_dental_system_reads_their_insurance_from_there(self):
        check = await checks.quick_check(self.db, self.clinic, 13, name=" Elephant Dent ", by=self.ada.id, now=NOW)
        await self.db.commit()
        self.assertEqual((check.kind, check.state, check.patient_ref, check.person_name, check.asked_by, check.visit_on),
                         (checks.QUICK, checks.DUE, 13, "Elephant Dent", self.ada.id, None))
        self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check()
        self.assertEqual((saved.outcome, saved.insurer_name, saved.charged), ("covered", "Metlife Dental", True))
        [question] = self.insurer.asked
        self.assertEqual((question.visit_on, question.member_id), (None, MEMBER_ID))   # asked about today
        self.assertIn(("carrier", 9), self.system.asked)                               # a person is waiting

    async def test_a_quick_check_is_tried_once(self):
        self.insurer.script = [NOT_ANSWERING]
        check = await checks.quick_check(self.db, self.clinic, 13, name="Elephant Dent", by=self.ada.id, now=NOW)
        await self.db.commit()
        self.assertEqual(await self.run_check(check), "done")
        saved = await self.only_check()
        self.assertEqual((saved.state, saved.outcome, saved.reason), (checks.DONE, "no_answer", rule.INSURER_NOT_ANSWERING))

    async def test_a_quick_check_needs_eligibility_switched_on(self):
        self.settings.enabled = False
        await self.db.commit()
        with self.assertRaises(Conflict):
            await checks.quick_check(self.db, self.clinic, 13, name="Elephant Dent", by=self.ada.id, now=NOW)
        with self.assertRaises(Conflict):
            await checks.quick_check_typed(self.db, self.clinic, AnAnswerThatCountsTests.typed(self), by=self.ada.id,
                                           now=NOW, source=self.insurer)
        self.assertEqual((await self.checks_of(), self.insurer.asked), ([], []))


class AQuickCheckOfSomeoneNewTests(WithChecks):
    def typed(self, **changes) -> checks.Typed:
        base = dict(payer_id="77777", insurer=" Delta Dental of California ", member_id="W884122901",
                    patient=Person("Jordan", "Miles", date(1988, 4, 12)))
        return checks.Typed(**{**base, **changes})

    async def quick(self, **changes) -> EligibilityCheck:
        check = await checks.quick_check_typed(self.db, self.clinic, self.typed(**changes), by=self.ada.id, now=NOW,
                                               source=self.insurer)
        await self.db.commit()
        return check

    async def test_it_is_asked_at_once_under_the_clinics_npi_and_only_the_result_is_saved(self):
        seen = []

        async def during():
            seen.append((self.db.in_transaction(), await self.checks_of()))

        self.insurer.during = during
        check = await self.quick()
        self.assertEqual(seen, [(False, [])])        # nothing is stored while the insurer is asked
        [question] = self.insurer.asked
        self.assertEqual((question.payer_id, question.npi, question.member_id, question.visit_on, question.patient),
                         ("77777", NPI, "W884122901", None, None))
        self.assertEqual(question.policyholder, Person("Jordan", "Miles", date(1988, 4, 12)))
        self.assertEqual(question.reference, str(check.id))
        self.assertEqual(self.insurer.waits, [checks.WAITING_WITHIN])     # a person is at the page
        saved = await self.only_check()
        self.assertEqual((saved.kind, saved.state, saved.outcome, saved.person_name, saved.asked_by),
                         (checks.QUICK, checks.DONE, "covered", "Jordan Miles", self.ada.id))
        self.assertEqual((saved.insurer_name, saved.holder, saved.reference, saved.charged, saved.attempts),
                         ("Delta Dental of California", "self", "ec_active", True, 1))
        self.assertEqual((saved.appointment_id, saved.patient_ref, saved.visit_on, saved.due_at), (None, None, None, None))
        self.assertEqual(utc(saved.checked_at), NOW)
        kept = " ".join(str(getattr(saved, column.name)) for column in EligibilityCheck.__table__.columns)
        for detail in ("W884122901", "1988", "04-12"):
            self.assertNotIn(detail, kept)
        self.assertEqual(self.system.asked, [])      # nothing is read from the dental system

    async def test_today_is_the_clinics_own_day(self):
        self.clinic.clinic_timezone = "Pacific/Auckland"    # already Friday there
        await self.db.commit()
        await self.quick()
        self.assertEqual(self.insurer.todays, [FRIDAY])

    async def test_a_plan_held_by_someone_else_is_asked_about_through_the_policyholder(self):
        check = await self.quick(policyholder=Person("Robin", "Miles", date(1961, 9, 30)), relationship=rule.CHILD)
        [question] = self.insurer.asked
        self.assertEqual((question.policyholder.first_name, question.patient.first_name, question.relationship),
                         ("Robin", "Jordan", rule.CHILD))
        self.assertEqual((check.holder, check.person_name), ("child", "Jordan Miles"))

    async def test_a_rejection_says_what_to_fix(self):
        self.insurer.usual = MEMBER_NOT_FOUND
        check = await self.quick()
        self.assertEqual((check.state, check.outcome, check.reason, check.whose, check.charged),
                         (checks.DONE, "to_fix", rule.MEMBER_NOT_FOUND, rule.PATIENT, True))

    async def test_an_insurer_not_answering_is_theirs_to_try_again(self):
        self.insurer.script = [NOT_ANSWERING]
        check = await self.quick()
        self.assertEqual((check.state, check.outcome, check.charged, check.fingerprint), (checks.DONE, "no_answer", False, None))
        self.assertFalse(await checks.any_due(self.db, now=NOW + timedelta(hours=1)))   # nothing asks again by itself

    async def test_what_is_missing_is_said_without_asking_or_paying(self):
        check = await self.quick(patient=Person("Jordan", "Miles", None))
        self.assertEqual((check.outcome, check.reason, check.attempts, check.first_tried_at, check.charged),
                         ("to_fix", rule.BIRTH_DATE_MISSING, 0, None, False))
        self.assertEqual(self.insurer.asked, [])


class TheWorkerTests(WithChecks):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        @asynccontextmanager
        async def session():
            yield self.db

        self.rung = AsyncMock()
        self.clock = NOW
        for active in (patch.object(checks, "_now", lambda: self.clock),
                       patch.object(write_back, "_now", lambda: self.clock),
                       patch.object(worker, "worker_session", session),
                       patch.object(sweep_worker, "worker_session", session),
                       patch.object(line_queue, "ring_eligibility_checks", self.rung),
                       patch.object(checks.checking, "eligibility_source", lambda: self.insurer)):
            active.start()
            self.addCleanup(active.stop)

    async def test_the_sweep_plans_the_checks_that_came_due_and_rings_the_job(self):
        visit = await self.visit(FRIDAY)
        await sweep_worker._look_after_eligibility()
        self.assertEqual((await self.only_check(visit)).state, checks.DUE)
        self.rung.assert_awaited_once_with()

    async def test_the_sweep_rings_nothing_while_no_check_is_due(self):
        await self.visit(MONDAY)                          # due tomorrow morning
        await sweep_worker._look_after_eligibility()
        self.rung.assert_not_awaited()
        self.assertEqual(await self.checks_of(), [])

    async def test_the_sweep_rings_for_a_retry_that_came_due(self):
        visit = await self.visit(FRIDAY)
        self.insurer.script = [NOT_ANSWERING]
        await self.run_check(await self.planned_check(visit, NOW), NOW)   # again at 15:01
        self.clock = NOW + timedelta(seconds=59)
        await sweep_worker._look_after_eligibility()
        self.rung.assert_not_awaited()
        self.clock = NOW + timedelta(minutes=1)
        await sweep_worker._look_after_eligibility()
        self.rung.assert_awaited_once_with()

    async def test_trouble_with_eligibility_never_stops_the_sweep(self):
        with patch.object(checks, "plan", AsyncMock(side_effect=RuntimeError("database gone"))), \
                self.assertLogs(sweep_worker.logger, level="ERROR"):
            await sweep_worker._look_after_eligibility()
        self.rung.assert_not_awaited()

    async def test_the_job_asks_the_insurers_the_checks_that_are_due(self):
        first, second = await self.visit(FRIDAY), await self.visit(FRIDAY, "11:00", pat_num=14)
        self.system.people[14] = person(14, "Giraffe", "Dent", "1980-05-05")
        self.system.plans[14] = [coverage(coverage_id=19, policyholder_id=14, member_id="55566677")]
        await self.plan()
        self.assertEqual(await worker.run_checks(), {"status": "checked", "done": 2, "writes": {"written": 2},
                                                     "more_due": False})
        self.assertEqual([(await self.only_check(visit)).outcome for visit in (first, second)], ["covered", "covered"])
        self.assertEqual(sorted(self.system.verified), [(18, THURSDAY), (19, THURSDAY)])   # each plan, the day it was checked
        self.rung.assert_not_awaited()

    async def test_the_job_leaves_what_it_did_not_reach_to_the_next_one(self):
        await self.visit(FRIDAY), await self.visit(FRIDAY, "11:00")
        await self.plan()
        with patch.object(checks, "BATCH", 1):
            result = await worker.run_checks()
        self.assertEqual((result["done"], result["more_due"]), (1, True))
        self.rung.assert_awaited_once_with()       # behind whatever else is waiting

    async def test_the_job_starts_no_new_check_once_its_time_is_up(self):
        await self.visit(FRIDAY)
        await self.plan()
        self.assertEqual(await worker.run_checks(budget=0), {"status": "checked", "writes": {}, "more_due": True})
        self.assertEqual(self.insurer.asked, [])
        self.rung.assert_awaited_once_with()

    async def test_people_who_asked_are_answered_before_fumisyncs_own_checks(self):
        own, asked = await self.visit(FRIDAY), await self.visit(FRIDAY, "11:00", pat_num=14)
        self.system.people[14] = person(14, "Giraffe", "Dent", "1980-05-05")
        self.system.plans[14] = [coverage(coverage_id=19, policyholder_id=14, member_id="55566677")]
        await self.plan(NOW - timedelta(minutes=20))               # due the longest
        await self.asked_check(asked, NOW)
        result = await checks.run_due(self.db, limit=1, now=NOW, source=self.insurer)
        self.assertEqual(result, {"done": 1, "more_due": True})
        self.assertEqual(self.insurer.asked[0].member_id, "55566677")
        self.assertEqual([check.state for check in await self.checks_of(own)], [checks.DUE])


class RingingTheJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_job_is_queued_for_the_clinics_worker_with_time_for_a_slow_insurer(self):
        queue = MagicMock()
        with patch.object(line_queue, "appointments_queue", queue):
            await line_queue.ring_eligibility_checks()
        [call] = queue.enqueue.call_args_list
        self.assertEqual(call.args, (line_queue.ELIGIBILITY_JOB,))
        self.assertEqual(call.kwargs["job_timeout"], line_queue.ELIGIBILITY_TIMEOUT)
        # Time to start checks, then the last one's insurer taking its two minutes; and a check
        # stays its worker's for longer than the job can run.
        self.assertGreater(line_queue.ELIGIBILITY_TIMEOUT, worker.BUDGET + ANSWER_WITHIN + 60)
        self.assertGreater(checks.ASKING_FOR.total_seconds(), line_queue.ELIGIBILITY_TIMEOUT)

    async def test_the_job_named_is_the_real_one(self):
        module, _, name = line_queue.ELIGIBILITY_JOB.rpartition(".")
        self.assertIs(getattr(importlib.import_module(module), name), worker.eligibility_checks_job)

    async def test_a_ring_redis_lost_is_not_an_error_for_the_caller(self):
        queue = MagicMock()
        queue.enqueue.side_effect = ConnectionError("Redis is down")
        with patch.object(line_queue, "appointments_queue", queue), self.assertLogs(line_queue.logger, level="ERROR"):
            await line_queue.ring_eligibility_checks()      # the sweep rings again

    async def test_the_sweep_looks_after_eligibility(self):
        import inspect
        self.assertIn("await _look_after_eligibility()", inspect.getsource(sweep_worker.sweep))


class ReadinessTests(unittest.TestCase):
    def test_the_code_is_not_ready_without_its_tables_and_the_indexes_it_relies_on(self):
        probes = " ".join(database.REQUIRED_SCHEMA)
        for table in ("clinic_insurers", "clinic_eligibility", "eligibility_checks"):
            self.assertIn(f"FROM {table} ", probes)
        for column in EligibilityCheck.__table__.columns:
            if column.name != "id":
                self.assertIn(column.name, probes)
        self.assertEqual(database.REQUIRED_INDEXES["eligibility_checks"],
                         ("uq_eligibility_checks_waiting", "uq_eligibility_checks_own"))


class TheSameQuestionTests(unittest.TestCase):
    def question(self, **changes) -> rule.Question:
        base = dict(payer_id="10134", npi=NPI, member_id=MEMBER_ID, policyholder=Person("Elephant", "Dent", date(1984, 2, 29)),
                    visit_on=FRIDAY, reference="one")
        return rule.Question(**{**base, **changes})

    def test_the_day_and_fumisyncs_own_reference_are_no_part_of_it(self):
        self.assertEqual(check_timing.same_question(self.question()),
                         check_timing.same_question(self.question(visit_on=None, reference="two")))

    def test_capitals_and_spaces_around_are_no_part_of_it(self):
        typed = self.question(payer_id=" 10134 ", member_id=" 88877788",
                              policyholder=Person(" elephant", "DENT ", date(1984, 2, 29)))
        self.assertEqual(check_timing.same_question(self.question()), check_timing.same_question(typed))
        lettered = self.question(member_id="w884122901")
        self.assertEqual(check_timing.same_question(lettered), check_timing.same_question(self.question(member_id="W884122901")))

    def test_nothing_else_is_read_as_alike(self):
        # A member ID or a name a person just corrected is another question: it must be asked.
        usual = check_timing.same_question(self.question())
        for corrected in (self.question(member_id="888-777-88"), self.question(member_id="888 777 88"),
                          self.question(policyholder=Person("Elephant", "D'ent", date(1984, 2, 29))),
                          self.question(policyholder=Person("Ele phant", "Dent", date(1984, 2, 29)))):
            self.assertNotEqual(check_timing.same_question(corrected), usual)

    def test_anything_an_insurer_tells_members_apart_by_makes_another_question(self):
        usual = check_timing.same_question(self.question())
        holder, child = Person("Elephant", "Dent", date(1984, 2, 29)), Person("Calf", "Dent", date(2015, 6, 1))
        others = [self.question(payer_id="62308"), self.question(npi="1234567893"), self.question(member_id="88877789"),
                  self.question(policyholder=Person("Elephant", "Dent", date(1984, 3, 1))),
                  self.question(policyholder=Person("Elephant", "Dente", date(1984, 2, 29))),
                  self.question(policyholder=Person("Elefant", "Dent", date(1984, 2, 29))),
                  self.question(policyholder=Person("Elephant", "Dent", None)),
                  self.question(patient=child, relationship=rule.CHILD),
                  self.question(patient=holder, relationship=rule.SPOUSE)]
        keys = [check_timing.same_question(other) for other in others]
        self.assertNotIn(usual, keys)
        self.assertEqual(len(set(keys)), len(keys))
        on_the_plan = self.question(patient=child, relationship=rule.CHILD)
        self.assertNotEqual(check_timing.same_question(on_the_plan),
                            check_timing.same_question(self.question(patient=child, relationship=rule.OTHER_ADULT)))


if __name__ == "__main__":
    unittest.main()
