"""A clinic's settings page (services.clinic_settings).

GET: the clinic's whole team (staff included). Every change: the clinic's admins and
managers only. No DSO role opens a clinic's settings (rbac.on_clinic_team).
"""
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import (
    chair_map_in, chair_map_value, clinic_details_in, clinic_settings_out, crm_connection_in, dental_keys_in,
    keys_saved_out, webhook_secret_rotate_in, webhook_secret_rotated_out, webhook_secret_stopped_out,
)
from app.security.oauth2 import get_current_user
from app.security.rbac import can_manage_clinic, require_clinic_access, require_clinic_manage
from app.services import clinic_settings

router = APIRouter(prefix="/clinics/{clinic_id}/settings", tags=["Clinic Settings"])


@router.get("", response_model=clinic_settings_out)
async def get_clinic_settings(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    can_edit = await can_manage_clinic(db, current_user.id, clinic_id)
    return await clinic_settings.settings_page(db, clinic, can_edit=can_edit)


@router.put("/dental-keys", response_model=keys_saved_out)
async def change_dental_keys(clinic_id: UUID, payload: dental_keys_in, current_user: Users = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await clinic_settings.change_dental_keys(db, clinic, developer_key=payload.developer_key,
                                                    customer_key=payload.customer_key, by=current_user)


@router.put("/crm-connection", response_model=keys_saved_out)
async def change_crm_connection(clinic_id: UUID, payload: crm_connection_in,
                                current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await clinic_settings.change_crm_connection(db, clinic, api_key=payload.api_key,
                                                       location_id=payload.location_id,
                                                       calendar_id=payload.calendar_id, by=current_user)


@router.put("/chair-map", status_code=204)
async def change_chair_map(clinic_id: UUID, payload: chair_map_in, current_user: Users = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    await clinic_settings.change_chair_map(db, clinic, chair_map=chair_map_value(payload.chair_map), by=current_user)


@router.patch("", status_code=204)
async def change_clinic_details(clinic_id: UUID, payload: clinic_details_in,
                                current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    await clinic_settings.change_clinic_details(db, clinic, by=current_user, clinic_name=payload.clinic_name,
                                               clinic_timezone=payload.clinic_timezone)


@router.post("/webhook-secret", response_model=webhook_secret_rotated_out)
async def rotate_webhook_secret(clinic_id: UUID, payload: webhook_secret_rotate_in,
                                current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """A new secret, shown once: paste it into the CRM workflow. The old one keeps working for
    24 hours, or until the CRM sends the new one; stop_old_now ends it at once."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await clinic_settings.rotate_webhook_secret(db, clinic, stop_old_now=payload.stop_old_now, by=current_user)


@router.delete("/webhook-secret/old", response_model=webhook_secret_stopped_out)
async def stop_old_webhook_secret(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                                  db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await clinic_settings.stop_old_webhook_secret(db, clinic, by=current_user)
