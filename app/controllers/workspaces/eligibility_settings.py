"""A clinic's Settings, Eligibility (services.eligibility.settings).

GET: the clinic's whole team (staff included). Changes: the clinic's admins and managers; and
only its admin switches eligibility on or off or changes the NPI (the service checks that). No
DSO role opens a clinic's settings (rbac.on_clinic_team).
"""
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import (
    clinic_insurers_out, eligibility_npi_in, eligibility_settings_in, eligibility_settings_out,
    eligibility_switch_on_in, insurer_choice_in, insurer_choices_out, insurer_chosen_out, npi_lookup_out,
)
from app.security.oauth2 import get_current_user
from app.security.rbac import require_clinic_access, require_clinic_manage
from app.services.agreements import seen_from
from app.services.eligibility import settings

router = APIRouter(prefix="/clinics/{clinic_id}/settings/eligibility", tags=["Eligibility Settings"])


@router.get("", response_model=eligibility_settings_out)
async def get_eligibility_settings(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                                   db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await settings.page(db, clinic, viewer=current_user)


@router.patch("", response_model=eligibility_settings_out)
async def change_eligibility_settings(clinic_id: UUID, payload: eligibility_settings_in,
                                      current_user: Users = Depends(get_current_user),
                                      db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await settings.change(db, clinic, by=current_user, automatic=payload.automatic,
                                 check_hour=payload.check_hour, bell=payload.bell,
                                 morning_email=payload.morning_email, write_back=payload.write_back)


@router.get("/npi/{npi}", response_model=npi_lookup_out)
async def look_up_npi(clinic_id: UUID, npi: str, current_user: Users = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await settings.look_up_npi(db, clinic, npi)


@router.post("/switch-on", response_model=eligibility_settings_out)
async def switch_eligibility_on(clinic_id: UUID, payload: eligibility_switch_on_in, request: Request,
                                current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await settings.switch_on(db, clinic, by=current_user, npi=payload.npi, automatic=payload.automatic,
                                    terms_version=payload.terms_version, seen=seen_from(request))


@router.put("/npi", response_model=eligibility_settings_out)
async def change_eligibility_npi(clinic_id: UUID, payload: eligibility_npi_in, request: Request,
                                 current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await settings.change_npi(db, clinic, by=current_user, npi=payload.npi,
                                     terms_version=payload.terms_version, seen=seen_from(request))


@router.post("/switch-off", response_model=eligibility_settings_out)
async def switch_eligibility_off(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                                 db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await settings.switch_off(db, clinic, by=current_user)


@router.get("/insurers", response_model=clinic_insurers_out)
async def list_clinic_insurers(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                               db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await settings.insurers_page(db, clinic)


@router.get("/insurers/search", response_model=insurer_choices_out)
async def search_insurers(clinic_id: UUID, query: str = Query(max_length=100),
                          current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await require_clinic_manage(db, current_user.id, clinic_id)
    return await settings.search_insurers(db, query)


@router.put("/insurers/{insurer_id}", response_model=insurer_chosen_out)
async def choose_insurer(clinic_id: UUID, insurer_id: UUID, payload: insurer_choice_in,
                         current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await settings.choose_insurer(db, clinic, insurer_id, by=current_user, payer_ref=payload.payer_ref,
                                         payer_id=payload.payer_id)
