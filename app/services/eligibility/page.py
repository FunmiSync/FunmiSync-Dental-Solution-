"""The Eligibility page: a clinic's coming visits with what their insurance check found, the ones
to fix before the patient arrives, and Quick checks (controllers.workspaces.eligibility).

For the clinic's own team only: it names patients, and no DSO role opens it (rbac.on_clinic_team).

Where a visit stands is decided in one place, app.domain.check_standing, for this page, the bell
and the morning email (services.eligibility.notices) and FumiSync's own planning of checks
(services.eligibility.checks) alike: by its checks that were not dropped and are about the
patient it is for now (a visit given to another patient does not stand by the first one's
answer), read for the day it is on now. In the page's own words (status):
- covered: the insurer shows active dental coverage on the visit's day.
- fix: the insurer said no, could not match what is on file, or did not say (NEEDS_FIXING).
- waiting: nobody answered yet; FumiSync asks again by itself, at retry_at.
- no_answer: nobody answered for as long as FumiSync kept asking; a person can ask again.
- not_checked: FumiSync could not ask, for a reason that is its own to fix.
- checking: asked for, and not answered yet.
- no_insurance: the dental system has no dental plan for the patient.
- self_pay: a person said the patient pays themselves.
- unchecked: no check speaks for the day the visit is on; check_at says when FumiSync makes one
  by itself.
An answer taken for another day (the visit moved since) is read for the day the visit is on now:
what needs fixing still does, and coverage whose dates the insurer gave says whether it reaches
the new day. "Covered" with no such date said only that the plan was active on the day asked
about: the visit is unchecked for its new day, and the card says what was found for the old one.
What is shown as unchecked is exactly what FumiSync still owes a check (the same rule plans it),
and that check asks the insurer: the answer set aside here is not counted again there. A visit
moved away and back stands by the answer it had for this day.

Every time on the page is the clinic's own wall-clock time, as text ("2026-12-16T08:30"): the
page shows the clinic's day, wherever the person reading it sits.

Nothing a person types for a Quick check is kept (services.eligibility.checks), and nothing of a
patient is ever logged here.
"""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import and_, or_, select

from app.domain import check_standing, check_timing, eligibility
from app.domain import insurers as insurer_rule
from app.domain.appointment_status import SCHEDULED
from app.domain.eligibility import Finding, Outcome, Person
from app.domain.errors import IncompleteAnswer, IntegrationError
from app.infrastructure import line_queue
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.practice.ports import PracticeSystem
from app.integrations.practice.registry import (
    practice_provider, practice_system_for, practice_system_name, reads_insurance,
)
from app.models.entities import Appointments, ClinicEligibility, EligibilityCheck, Patients, RegisteredClinics, Users
from app.security.encryption import decode_secret
from app.services import clinic_time
from app.services.booking_rules import DATETIME_FORMAT
from app.services.eligibility import checks
from app.services.eligibility import settings as eligibility_settings
from app.services.errors import Conflict, InvalidRequest, NotFound, OperationFailed

logger = logging.getLogger(__name__)

COVERED, FIX, WAITING, NO_ANSWER, NOT_CHECKED, CHECKING, NO_INSURANCE, SELF_PAY, UNCHECKED = STATUSES = (
    "covered", "fix", "waiting", "no_answer", "not_checked", "checking", "no_insurance", "self_pay", "unchecked")
_STATUS = {Outcome.COVERED: COVERED, Outcome.NOT_COVERED: FIX, Outcome.TO_FIX: FIX, Outcome.UNSURE: FIX,
           Outcome.NO_ANSWER: NO_ANSWER, Outcome.NOT_CHECKED: NOT_CHECKED}

DAYS_SHOWN = 6                   # the strip of days across the page
DAYS_LOOKED_AT = 14              # how far the strip looks for them: weekend days only show with visits
FIX_AHEAD = timedelta(days=30)   # how far ahead "Fix before they arrive" reads
FIX_LIMIT = 50
RECENT = 5                       # Quick checks under the Quick check card
PEOPLE_LIMIT = 20
HISTORY_PAGE, HISTORY_MOST = 30, 100
DAY_MOST = 300                   # visits one press of "Check all" asks for
CANNOT_ASK = (IntegrationError, CircuitBreakerOpenError)  # whatever stops a system from answering

PAST_DAY = "This day has already passed."
NO_SUCH_CHECK = "This check was not found."


@dataclass(frozen=True)
class _Standing:
    """Where a visit, or one check, stands. check: the check that says so. finding: the insurer's
    finding, read for the visit's own day. earlier: for a visit that is unchecked because it
    moved, the check that found it covered on the day it was on before."""
    status: str
    check: object | None = None
    finding: Finding | None = None
    earlier: object | None = None


@dataclass(frozen=True)
class _Told:
    """What the words on a card are made with."""
    system: str            # the clinic's dental system, by its own name
    tz_name: str | None
    today: date
    people: dict           # who pressed Check, by user id: their name
    automatic: bool = True  # FumiSync makes the clinic's checks by itself (not by hand only)


# ------------------------------------------------------------------ the page

async def page(db, clinic: RegisteredClinics, *, day: date | None = None, start: date | None = None,
               now: datetime | None = None) -> dict:
    """The page for one day. day: the day whose visits are listed (the next day of the strip after
    today, when left out: the one the front desk prepares for). start: the first day of the strip
    (today, when left out or past). A clinic that has not switched eligibility on gets the page's
    frame and nothing in it."""
    at = now or _now()
    wall = _wall(at, clinic.clinic_timezone)
    today = wall.date()
    chosen = await checks.settings_for(db, clinic.id)
    frame = _frame(clinic, chosen, wall)
    if not frame["enabled"]:
        return {**frame, "day": today, "days": [], "can_go_back": False, "to_fix": [], "to_fix_total": 0,
                "visits": [], "recent": []}
    first = max(start or today, today)
    last = max(first + timedelta(days=DAYS_LOOKED_AT - 1), today + FIX_AHEAD, day or today)
    visits = await _visits(db, clinic.id, min(today, day or today), last)
    standing = await _standings(db, clinic.id, visits)
    by_day: dict[date, list] = {}
    for visit in visits:
        by_day.setdefault(visit.on, []).append(visit)
    strip = _strip(first, by_day)
    if day is None:
        day = next((coming for coming in strip if coming > today), strip[0] if strip else today)
    listed = by_day.get(day, [])
    fixing = [visit for visit in visits if visit.on >= today and standing[visit.id].status == FIX]
    recent = list(await db.scalars(
        select(EligibilityCheck)
        .where(EligibilityCheck.clinic_id == clinic.id, EligibilityCheck.kind == checks.QUICK,
               EligibilityCheck.state != checks.DROPPED)
        .order_by(EligibilityCheck.created_at.desc()).limit(RECENT)))
    carded = listed + fixing[:FIX_LIMIT]
    names = await _patient_names(db, {visit.pat_id for visit in carded})
    automatic, check_hour = frame["automatic"], frame["check_hour"]
    told = _Told(frame["dental_system"], clinic.clinic_timezone, today, await _people(
        db, [_said_by(standing[visit.id]) for visit in carded] + recent), automatic)

    def card(visit) -> dict:
        return _visit_out(visit, standing[visit.id], names.get(visit.pat_id), told,
                          check_at=_check_at(visit, standing[visit.id], automatic, check_hour, clinic.clinic_timezone))

    return {
        **frame,
        "day": day,
        "days": [_day_out(shown, [standing[visit.id] for visit in by_day.get(shown, [])],
                          automatic=automatic, check_hour=check_hour, wall=wall) for shown in strip],
        "can_go_back": first > today,
        "to_fix": [card(visit) for visit in fixing[:FIX_LIMIT]],
        "to_fix_total": len(fixing),
        "visits": [card(visit) for visit in listed],
        "recent": [_quick_out(check, told) for check in recent],
    }


def _frame(clinic: RegisteredClinics, chosen: ClinicEligibility | None, wall: datetime) -> dict:
    available = reads_insurance(practice_provider(clinic))
    return {
        "available": available,
        "enabled": bool(available and chosen is not None and chosen.enabled),
        "dental_system": practice_system_name(clinic),
        "automatic": bool(chosen.automatic) if chosen is not None else True,
        "check_hour": chosen.check_hour if chosen is not None else check_timing.CHECK_HOUR,
        "today": wall.date(),
        "now": _text(wall),
    }


@dataclass(frozen=True)
class _Visit:
    id: UUID
    pat_id: UUID
    on: date
    start_time: str
    new_patient: bool
    booked_at: datetime | None


async def _visits(db, clinic_id: UUID, first: date, last: date, *, only: UUID | None = None) -> list[_Visit]:
    """The clinic's booked visits from first to last, in the order they start."""
    wanted = [Appointments.clinic_id == clinic_id, Appointments.status == SCHEDULED,
              Appointments.date >= first.isoformat(), Appointments.date <= last.isoformat()]
    if only is not None:
        wanted = [Appointments.clinic_id == clinic_id, Appointments.id == only]
    rows = await db.execute(
        select(Appointments.id, Appointments.pat_id, Appointments.date, Appointments.start_time,
               Appointments.new_patient, Appointments.booked_at)
        .where(*wanted).order_by(Appointments.start_time, Appointments.id))
    visits = []
    for row in rows:
        on = _day(row.date)
        if on is not None:
            visits.append(_Visit(row.id, row.pat_id, on, row.start_time, bool(row.new_patient), row.booked_at))
    return visits


async def _standings(db, clinic_id: UUID, visits: list[_Visit]) -> dict[UUID, _Standing]:
    """Where each of these visits stands: read from their checks, in one question, by the one
    rule everything reads a visit with (domain.check_standing)."""
    if not visits:
        return {}
    days = {visit.id: visit.on for visit in visits}
    patient = {visit.id: visit.pat_id for visit in visits}
    wanted = [EligibilityCheck.clinic_id == clinic_id, EligibilityCheck.kind == checks.VISIT,
              EligibilityCheck.state != checks.DROPPED]
    if len(visits) == 1:
        wanted.append(EligibilityCheck.appointment_id == visits[0].id)
    else:
        # Every visit asked about is booked and inside these days: the clinic's checks of such
        # visits are read together, instead of naming hundreds of visits one by one.
        first, last = min(days.values()), max(days.values())
        wanted.append(EligibilityCheck.appointment_id.in_(
            select(Appointments.id).where(Appointments.clinic_id == clinic_id, Appointments.status == SCHEDULED,
                                          Appointments.date >= first.isoformat(),
                                          Appointments.date <= last.isoformat())))
    had: dict[UUID, list] = {}
    for check in await db.scalars(select(EligibilityCheck).where(*wanted)
                                  .order_by(EligibilityCheck.created_at, EligibilityCheck.id)):
        if check.appointment_id in days:
            had.setdefault(check.appointment_id, []).append(check)
    return {visit_id: _shown(check_standing.standing(had.get(visit_id, ()), patient_id=patient[visit_id], day=day))
            for visit_id, day in days.items()}


def _shown(standing: check_standing.Standing) -> _Standing:
    """A visit's standing in the page's own words."""
    if standing.check is None:
        return _Standing(UNCHECKED, earlier=standing.earlier)
    return _of(standing.check, standing.finding)


def _of(check: EligibilityCheck, finding: Finding | None = None) -> _Standing:
    """Where one check stands. finding: its finding as read for the day its visit is on now, when
    it is a visit's; left out, the check is read as it was answered (a Quick check, a row in the
    list of every check)."""
    if check.state == checks.DUE:
        if check.outcome == Outcome.NO_ANSWER.value:
            return _Standing(WAITING, check, checks.finding_of(check))
        return _Standing(CHECKING, check)
    if check.outcome == checks.SELF_PAY:
        return _Standing(SELF_PAY, check)
    if check.outcome == checks.NO_INSURANCE:
        return _Standing(NO_INSURANCE, check)
    finding = finding or checks.finding_of(check)
    return _Standing(_STATUS[finding.outcome], check, finding)


def _strip(first: date, by_day: dict[date, list]) -> list[date]:
    """The days across the page, from first: working days, and a weekend day the clinic has
    visits on."""
    strip = []
    for ahead in range(DAYS_LOOKED_AT):
        day = first + timedelta(days=ahead)
        if day.weekday() < check_timing.SATURDAY or by_day.get(day):
            strip.append(day)
        if len(strip) == DAYS_SHOWN:
            break
    return strip


def _day_out(day: date, standings: list[_Standing], *, automatic: bool, check_hour: int, wall: datetime) -> dict:
    """One day of the strip. checks_at: when FumiSync checks the day's visits by itself, while
    that is still to come and some have no check."""
    counts = Counter(standing.status for standing in standings)
    usual = check_timing.due(day, None, check_hour=check_hour)
    return {"day": day, "visits": len(standings), "counts": {status: counts.get(status, 0) for status in STATUSES},
            "checks_at": _text(usual) if automatic and counts.get(UNCHECKED) and usual > wall else None}


def _check_at(visit: _Visit, standing: _Standing, automatic: bool, check_hour: int, tz_name: str | None) -> str | None:
    """When FumiSync checks a visit that has no check yet, by itself (domain.check_timing). A time
    already past: at its next look, a few minutes away."""
    if not automatic or standing.status != UNCHECKED:
        return None
    booked = _wall(_aware(visit.booked_at), tz_name) if visit.booked_at is not None else None
    return _text(check_timing.due(visit.on, booked, check_hour=check_hour))


# ------------------------------------------------------------------ what a card says

def _visit_out(visit: _Visit, standing: _Standing, name: str | None, told: _Told, *, check_at: str | None) -> dict:
    return {"appointment_id": visit.id, "patient_name": name or "Patient", "new_patient": visit.new_patient,
            "day": visit.on, "starts_at": _start(visit.start_time), "check_at": check_at,
            **_result(standing, told, day=visit.on)}


def _quick_out(check: EligibilityCheck, told: _Told) -> dict:
    """patient_ref: the dental system's own id for someone on file, so the page can check them
    again; None for someone typed from a card."""
    return {"id": check.id, "name": check.person_name or "Patient", "asked_at": _local(check.created_at, told.tz_name),
            "patient_ref": str(check.patient_ref) if check.patient_ref is not None else None,
            **_result(_of(check), told, day=None)}


def _result(standing: _Standing, told: _Told, *, day: date | None) -> dict:
    """A check's result in the clinic team's words. No patient detail is part of them."""
    check, finding = standing.check, standing.finding
    out = {"status": standing.status, "check_id": None, "insurer": None, "holder": None, "headline": None,
           "detail": None, "steps": [], "fixed_by": None, "checked_at": None, "checked_by": None, "retry_at": None}
    if check is None:
        before = standing.earlier
        if before is not None:
            # The visit moved since it was found covered: what was found, and for which day. The
            # insurer is asked about the new day (the answer for the old one is not counted again).
            insurer = (before.insurer_name or "").strip() or "The insurer"
            again = ("The visit has moved since, so it is checked again for its new day." if told.automatic
                     else "The visit has moved since. Press Check to ask about its new day.")
            out.update(insurer=before.insurer_name, holder=before.holder,
                       checked_at=_local(before.checked_at, told.tz_name), checked_by=told.people.get(before.asked_by),
                       headline="Not checked for its new day yet",
                       detail=f"{insurer} showed active dental coverage when this visit was checked for "
                              f"{_day_words(before.visit_on)}. {again}")
        return out
    out.update(check_id=check.id, insurer=check.insurer_name, holder=check.holder,
               checked_by=told.people.get(check.asked_by))
    if check.state == checks.DUE:
        out["retry_at"] = _local(check.due_at, told.tz_name) if standing.status == WAITING else None
    else:
        out["checked_at"] = _local(check.checked_at, told.tz_name)
    if finding is not None:
        # A Quick check nobody in the dental system stands behind was typed from a card.
        words = eligibility.words(finding, insurer=check.insurer_name or "", system=told.system, visit_on=day,
                                  today=told.today, typed=check.kind == checks.QUICK and check.patient_ref is None,
                                  own_plan=check.holder == checks.SELF)
        out.update(headline=words.headline, detail=words.detail, steps=list(words.steps), fixed_by=finding.fixed_by)
        if standing.status == COVERED and day is not None and check.visit_on is not None and check.visit_on != day:
            # Covered on a day the visit moved to: by the dates the insurer gave, not by a new question.
            out["detail"] = (f"{words.detail} This was checked for {_day_words(check.visit_on)}, before the visit "
                             "moved; the plan's dates reach the new day.")
        if standing.status == NO_ANSWER:
            # FumiSync stopped asking: the finding's own "keeps trying" would no longer be true.
            out.update(detail=f"FumiSync stopped asking after several tries. Nothing needs fixing in {told.system}.",
                       steps=["Press Check again."])
    elif standing.status == NO_INSURANCE:
        out.update(headline="No dental insurance on file",
                   detail=f"{told.system} has no dental plan for this patient.",
                   steps=[f"If the patient has dental insurance, add the plan in {told.system}.", "Press Check again."])
    elif standing.status == SELF_PAY:
        out.update(headline="Paying themselves", detail="Someone on the team said this visit needs no insurance check.")
    return out


async def _patient_names(db, patient_ids: set[UUID]) -> dict[UUID, str]:
    """The patients' names as FumiSync keeps them (encrypted at rest). One that cannot be read is
    left out, never shown garbled."""
    if not patient_ids:
        return {}
    names = {}
    for row in await db.execute(select(Patients.id, Patients.FName, Patients.LName)
                                .where(Patients.id.in_(list(patient_ids)))):
        name = " ".join(part for part in (_readable(row.FName), _readable(row.LName)) if part)
        if name:
            names[row.id] = name
    return names


def _readable(value: str | None) -> str:
    try:
        return (decode_secret(value) or "").strip()
    except Exception:
        return ""


def _said_by(standing: _Standing):
    """The check a card's words come from: the one the visit stands by, or the one that found it
    covered before it moved."""
    return standing.check or standing.earlier


async def _people(db, asked: list) -> dict[UUID, str]:
    """Who pressed Check, by name. A check FumiSync made by itself has nobody."""
    ids = {check.asked_by for check in asked if check is not None and check.asked_by is not None}
    if not ids:
        return {}
    return {row.id: row.full_name for row in await db.execute(
        select(Users.id, Users.full_name).where(Users.id.in_(list(ids))))}


async def to_fix(db, clinic: RegisteredClinics, *, now: datetime | None = None) -> dict:
    """How many coming visits need fixing: the count beside the page's name in the menu, the same
    visits as the page's "Fix before they arrive". 0 for a clinic that is not switched on."""
    wall = _wall(now or _now(), clinic.clinic_timezone)
    if not _frame(clinic, await checks.settings_for(db, clinic.id), wall)["enabled"]:
        return {"count": 0}
    today = wall.date()
    visits = await _visits(db, clinic.id, today, today + FIX_AHEAD)
    standing = await _standings(db, clinic.id, visits)
    return {"count": sum(1 for visit in visits if standing[visit.id].status == FIX)}


# ------------------------------------------------------------------ what a person asks for

async def check_visit(db, clinic: RegisteredClinics, appointment_id: UUID, *, by: Users,
                      now: datetime | None = None) -> dict:
    """"Check" and "Check again": the visit's card, as it stands once the check is asked for."""
    await checks.ask(db, clinic, appointment_id, by=by.id, now=now)
    await db.commit()
    await line_queue.ring_eligibility_checks()
    return await visit(db, clinic, appointment_id, now=now)


async def pays_themselves(db, clinic: RegisteredClinics, appointment_id: UUID, *, by: Users,
                          now: datetime | None = None) -> dict:
    """"Paying themselves": the visit's card afterwards."""
    await checks.switched_on(db, clinic)
    await checks.paying_themselves(db, clinic, appointment_id, by=by.id, now=now)
    await db.commit()
    return await visit(db, clinic, appointment_id, now=now)


async def visit(db, clinic: RegisteredClinics, appointment_id: UUID, *, now: datetime | None = None) -> dict:
    """One visit's card."""
    wall = _wall(now or _now(), clinic.clinic_timezone)
    found = await _visits(db, clinic.id, wall.date(), wall.date(), only=appointment_id)
    if not found:
        raise NotFound("This visit was not found.")
    chosen = await checks.settings_for(db, clinic.id)
    standing = (await _standings(db, clinic.id, found))[appointment_id]
    names = await _patient_names(db, {found[0].pat_id})
    automatic = bool(chosen is not None and chosen.enabled and chosen.automatic)
    told = _Told(practice_system_name(clinic), clinic.clinic_timezone, wall.date(),
                 await _people(db, [_said_by(standing)]), automatic)
    hour = chosen.check_hour if chosen is not None else check_timing.CHECK_HOUR
    return _visit_out(found[0], standing, names.get(found[0].pat_id), told,
                      check_at=_check_at(found[0], standing, automatic, hour, clinic.clinic_timezone))


async def check_day(db, clinic: RegisteredClinics, day: date, *, by: Users, now: datetime | None = None) -> dict:
    """"Check all": every visit of the day that has no check yet is asked for, as this person's
    checks. Visits already checked, being checked or paying themselves are left as they are.
    asked: how many."""
    at = now or _now()
    await checks.switched_on(db, clinic)
    if day < _wall(at, clinic.clinic_timezone).date():
        raise Conflict(PAST_DAY)
    user_id = by.id
    visits = await _visits(db, clinic.id, day, day)
    standing = await _standings(db, clinic.id, visits)
    waiting = [visit for visit in visits if standing[visit.id].status == UNCHECKED][:DAY_MOST]
    for visit in waiting:
        await checks.ask(db, clinic, visit.id, by=user_id, now=at)
    await db.commit()
    if waiting:
        await line_queue.ring_eligibility_checks()
    return {"asked": len(waiting)}


# ------------------------------------------------------------------ Quick check

async def find_people(db, clinic: RegisteredClinics, *, last_name: str, birth_date: date | None = None) -> dict:
    """People in the clinic's dental system, by last name (and birth date, to narrow it), for a
    Quick check of someone who is on file. Nothing of them is kept."""
    await checks.switched_on(db, clinic)
    last_name = " ".join(last_name.split())
    if len(last_name) < 2:
        raise InvalidRequest("Type at least 2 letters of the last name.")
    name = practice_system_name(clinic)
    system = _system(clinic)
    await db.commit()  # end the read: nothing waits on the dental system inside a transaction
    try:
        found = await system.find_patients(last_name=last_name, birth_date=birth_date.isoformat() if birth_date else "")
    except IncompleteAnswer as trouble:
        raise Conflict(f"{name} has too many patients with this last name to list. Add the date of birth.") from trouble
    except CANNOT_ASK as trouble:
        raise _no_answer(name, trouble) from trouble
    return {"items": [{"patient_ref": str(person.patient_id),
                       "name": f"{person.first_name} {person.last_name}".strip() or "Patient",
                       "birth_date": _day(person.birth_date)} for person in found[:PEOPLE_LIMIT]],
            "more": len(found) > PEOPLE_LIMIT}


async def quick_check_person(db, clinic: RegisteredClinics, patient_ref: int, *, by: Users,
                             now: datetime | None = None) -> dict:
    """A Quick check of someone in the dental system. Their name is read from there, never taken
    from the browser; their insurance is read by the worker, which asks. The check as it stands:
    being checked."""
    await checks.switched_on(db, clinic)
    user_id, user_name, name = by.id, by.full_name, practice_system_name(clinic)
    system = _system(clinic)
    await db.commit()  # end the read: nothing waits on the dental system inside a transaction
    try:
        person = await system.patient(patient_ref)
    except CANNOT_ASK as trouble:
        raise _no_answer(name, trouble) from trouble
    if person is None:
        raise NotFound(f"{name} has no such patient.")
    check = await checks.quick_check(db, clinic, patient_ref, by=user_id, now=now,
                                     name=f"{person.first_name} {person.last_name}")
    await db.commit()
    await line_queue.ring_eligibility_checks()
    return _quick_out(check, _told(clinic, now, {user_id: user_name}))


async def quick_check_typed(db, clinic: RegisteredClinics, *, by: Users, patient: Person, member_id: str,
                            payer_ref: str, payer_id: str, policyholder: Person | None = None,
                            relationship: str | None = None, now: datetime | None = None) -> dict:
    """A Quick check of someone who is not in the dental system, from what a person typed off the
    insurance card. The insurer is found again in the clearinghouse's list by the id the person's
    search showed: its name and id are never taken from the browser. Asked here, in the person's
    own request; only the result is saved."""
    await checks.switched_on(db, clinic)
    user_id, user_name = by.id, by.full_name
    member_id = "".join(member_id.split())
    if len(member_id) < 2:
        raise InvalidRequest("Type the member ID as it is printed on the card.")
    if policyholder is not None and relationship not in eligibility.RELATIONSHIPS:
        raise InvalidRequest("Say how the patient is related to the policyholder.")
    await db.commit()  # end the read: nothing waits on the clearinghouse inside a transaction
    payer = await eligibility_settings.listed_insurer(payer_ref, payer_id)
    if payer.checks != insurer_rule.CHECKS_SUPPORTED:
        raise Conflict(f"FumiSync cannot check with {payer.name} yet. Confirm this patient's coverage with "
                       f"{payer.name} directly.")
    typed = checks.Typed(payer_id=payer.payer_id, insurer=payer.name, member_id=member_id, patient=patient,
                         policyholder=policyholder, relationship=relationship)
    check = await checks.quick_check_typed(db, clinic, typed, by=user_id, now=now)
    await db.commit()
    return _quick_out(check, _told(clinic, now, {user_id: user_name}))


async def quick_check(db, clinic: RegisteredClinics, check_id: UUID, *, now: datetime | None = None) -> dict:
    """One Quick check as it stands now: what a page that is waiting for its answer reads."""
    check = await db.scalar(select(EligibilityCheck)
                            .where(EligibilityCheck.id == check_id, EligibilityCheck.clinic_id == clinic.id,
                                   EligibilityCheck.kind == checks.QUICK)
                            .execution_options(populate_existing=True))
    if check is None or check.state == checks.DROPPED:
        raise NotFound(NO_SUCH_CHECK)  # also for another clinic's
    return _quick_out(check, _told(clinic, now, await _people(db, [check])))


async def search_insurers(db, clinic: RegisteredClinics, query: str) -> dict:
    """The clearinghouse's insurers nearest to a name, for the Quick check of someone new."""
    await checks.switched_on(db, clinic)
    return await eligibility_settings.search_insurers(db, query)


# ------------------------------------------------------------------ every check

async def history(db, clinic: RegisteredClinics, *, before: datetime | None = None, after_id: UUID | None = None,
                  limit: int = HISTORY_PAGE, now: datetime | None = None) -> dict:
    """Every check of the clinic that was asked for, the newest first: a visit's and a Quick
    check alike. before, after_id: where the last page ended (its next), to read on from there.
    Both, because one press of "Check all" makes many checks at the same moment.

    A visit's check is named by the patient who was asked about (its own patient_id), never by
    who the visit is for today: a visit given to another patient leaves the first one's check
    under the first one's name."""
    limit = max(1, min(limit, HISTORY_MOST))
    wanted = [EligibilityCheck.clinic_id == clinic.id, EligibilityCheck.state != checks.DROPPED]
    if before is not None:
        before = _aware(before).astimezone(timezone.utc)
        earlier = EligibilityCheck.created_at < before
        if after_id is not None:
            earlier = or_(earlier, and_(EligibilityCheck.created_at == before, EligibilityCheck.id > after_id))
        wanted.append(earlier)
    rows = list(await db.scalars(select(EligibilityCheck).where(*wanted)
                                 .order_by(EligibilityCheck.created_at.desc(), EligibilityCheck.id).limit(limit + 1)))
    more, rows = len(rows) > limit, rows[:limit]
    names = await _patient_names(db, {row.patient_id for row in rows if row.patient_id is not None})
    told = _told(clinic, now, await _people(db, rows))
    items = []
    for row in rows:
        name = row.person_name if row.kind == checks.QUICK else names.get(row.patient_id)
        items.append({"id": row.id, "kind": row.kind, "name": name or "Patient", "visit_on": row.visit_on,
                      "asked_at": _local(row.created_at, told.tz_name), **_result(_of(row), told, day=row.visit_on)})
    last = rows[-1] if more and rows else None
    return {"items": items, "next": {"before": _aware(last.created_at), "after_id": last.id} if last else None}


# ------------------------------------------------------------------ small things

def _told(clinic: RegisteredClinics, now: datetime | None, people: dict) -> _Told:
    return _Told(practice_system_name(clinic), clinic.clinic_timezone,
                 _wall(now or _now(), clinic.clinic_timezone).date(), people)


def _system(clinic: RegisteredClinics) -> PracticeSystem:
    try:
        return practice_system_for(clinic)
    except CANNOT_ASK as trouble:
        raise _no_answer(practice_system_name(clinic), trouble) from trouble
    except LookupError as trouble:
        raise Conflict(checks.NOT_ON) from trouble


def _no_answer(system: str, trouble: Exception) -> OperationFailed:
    # The kind of failure only: nothing about a patient is ever logged.
    logger.warning("The dental system could not be read for a Quick check",
                   extra={"error_type": type(trouble).__name__})
    return OperationFailed(f"{system} did not answer just now. Try again in a minute.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _wall(at: datetime, tz_name: str | None) -> datetime:
    """The clinic's own wall clock at this moment."""
    return at.astimezone(clinic_time.zone(tz_name)).replace(tzinfo=None)


def _local(moment: datetime | None, tz_name: str | None) -> str | None:
    return _text(_wall(_aware(moment), tz_name)) if moment is not None else None


def _text(wall: datetime) -> str:
    return wall.strftime("%Y-%m-%dT%H:%M")


def _start(start_time: str | None) -> str | None:
    """A visit's start as the dental system keeps it, on the clinic's wall clock."""
    try:
        return _text(datetime.strptime(start_time or "", DATETIME_FORMAT))
    except ValueError:
        return None


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


def _day_words(day: date) -> str:
    """A day as a card's other words say it (domain.eligibility.words): "Dec 16, 2026"."""
    return f"{day:%b} {day.day}, {day.year}"
