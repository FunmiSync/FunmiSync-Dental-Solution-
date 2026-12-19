"""A clinic's Eligibility page (services.eligibility.page): its coming visits and what their
insurance check found, the ones to fix, and Quick checks.

The clinic's whole team (staff included) reads it and asks for checks: the front desk works here.
No DSO role opens it (rbac.on_clinic_team): it names patients. Switching eligibility on, and its
settings, are the clinic's Settings (controllers.workspaces.eligibility_settings).
"""
from datetime import date, datetime
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.eligibility import Person
from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import (
    eligibility_card_person_in, eligibility_day_checked_out, eligibility_history_out, eligibility_page_out,
    eligibility_people_out, eligibility_quick_check_in, eligibility_quick_check_out, eligibility_to_fix_out,
    eligibility_visit_out, insurer_choices_out,
)
from app.security.oauth2 import get_current_user
from app.security.rbac import require_clinic_access
from app.services.eligibility import page

router = APIRouter(prefix="/clinics/{clinic_id}/eligibility", tags=["Eligibility"])


@router.get("", response_model=eligibility_page_out)
async def get_eligibility_page(clinic_id: UUID, day: Optional[date] = None, start: Optional[date] = None,
                               current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.page(db, clinic, day=day, start=start)


@router.get("/to-fix", response_model=eligibility_to_fix_out)
async def count_visits_to_fix(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.to_fix(db, clinic)


@router.post("/visits/{appointment_id}/check", response_model=eligibility_visit_out)
async def check_visit(clinic_id: UUID, appointment_id: UUID, current_user: Users = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.check_visit(db, clinic, appointment_id, by=current_user)


@router.post("/visits/{appointment_id}/self-pay", response_model=eligibility_visit_out)
async def visit_pays_themselves(clinic_id: UUID, appointment_id: UUID,
                                current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.pays_themselves(db, clinic, appointment_id, by=current_user)


@router.post("/days/{day}/check", response_model=eligibility_day_checked_out)
async def check_day(clinic_id: UUID, day: date, current_user: Users = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.check_day(db, clinic, day, by=current_user)


@router.get("/people", response_model=eligibility_people_out)
async def find_people(clinic_id: UUID, last_name: str = Query(min_length=2, max_length=60),
                      birth_date: Optional[date] = None, current_user: Users = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.find_people(db, clinic, last_name=last_name, birth_date=birth_date)


@router.post("/people/{patient_ref}/quick-check", response_model=eligibility_quick_check_out)
async def quick_check_person(clinic_id: UUID, patient_ref: str = Path(pattern=r"^[0-9]{1,18}$"),
                             current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.quick_check_person(db, clinic, int(patient_ref), by=current_user)


@router.get("/insurers", response_model=insurer_choices_out)
async def search_insurers(clinic_id: UUID, query: str = Query(max_length=100),
                          current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.search_insurers(db, clinic, query)


@router.post("/quick-checks", response_model=eligibility_quick_check_out)
async def quick_check_typed(clinic_id: UUID, payload: eligibility_quick_check_in,
                            current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.quick_check_typed(
        db, clinic, by=current_user, patient=_person(payload.patient), member_id=payload.member_id,
        payer_ref=payload.payer_ref, payer_id=payload.payer_id,
        policyholder=_person(payload.policyholder) if payload.policyholder is not None else None,
        relationship=payload.relationship)


@router.get("/quick-checks/{check_id}", response_model=eligibility_quick_check_out)
async def get_quick_check(clinic_id: UUID, check_id: UUID, current_user: Users = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.quick_check(db, clinic, check_id)


@router.get("/checks", response_model=eligibility_history_out)
async def list_checks(clinic_id: UUID, before: Optional[datetime] = None, after_id: Optional[UUID] = None,
                      limit: int = Query(default=page.HISTORY_PAGE, ge=1, le=page.HISTORY_MOST),
                      current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await page.history(db, clinic, before=before, after_id=after_id, limit=limit)


def _person(typed: eligibility_card_person_in) -> Person:
    return Person(first_name=typed.first_name, last_name=typed.last_name, birth_date=typed.birth_date)
