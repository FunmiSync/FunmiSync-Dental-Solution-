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
    chair_map_in, chair_map_value, clinic_details_in, clinic_settings_out, crm_connection_in, dental_computer_in,
    dental_computer_saved_out, dental_keys_in, install_ask_in, installed_chairs_in, installed_chairs_out,
    installed_chairs_saved_out, it_contact_in, keys_saved_out, message_out, webhook_secret_rotated_out,
)
from app.security.oauth2 import get_current_user
from app.security.rbac import can_manage_clinic, require_clinic_access, require_clinic_manage
from app.services import clinic_settings, installed_settings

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


@router.put("/dental-computer", response_model=dental_computer_saved_out)
async def change_dental_computer(clinic_id: UUID, payload: dental_computer_in,
                                 current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The computer that sends the dental system's changes to FumiSync. FumiSync tells the
    system to send them once the clinic's first load is finished; saving again asks again."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await clinic_settings.change_computer_name(db, clinic, computer_name=payload.computer_name,
                                                      by=current_user)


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
async def rotate_webhook_secret(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                                db: AsyncSession = Depends(get_db)):
    """A new secret: paste it into the CRM workflow now. The old one stops at once, and the
    clinic's whole team is told in the app until the CRM sends the new one."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await clinic_settings.rotate_webhook_secret(db, clinic, by=current_user)


# ------------------------------------------------ a dental system installed on the clinic's server

@router.put("/installed/it-contact", status_code=204)
async def change_it_contact(clinic_id: UUID, payload: it_contact_in, current_user: Users = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    """Who the install key is emailed to, and install sessions are booked with."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    await installed_settings.change_it_contact(db, clinic, name=payload.name, email=str(payload.email),
                                               phone=payload.phone, by=current_user)


@router.post("/installed/email-key", response_model=message_out)
async def email_install_key(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    """Send the install key to the clinic's IT again."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await installed_settings.email_install_key(db, clinic, by=current_user)


@router.post("/installed/session", response_model=message_out)
async def ask_for_session(clinic_id: UUID, payload: install_ask_in, current_user: Users = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    """FumiSync's team installs the program with the clinic's IT on a session; asked again, the
    session booked is moved."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await installed_settings.ask_for_session(db, clinic, note=payload.note, by=current_user)


@router.post("/installed/new-key", response_model=message_out)
async def ask_for_new_key(clinic_id: UUID, payload: install_ask_in, current_user: Users = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    """The clinic moves to a new server: FumiSync's team sends a new install key."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await installed_settings.ask_for_new_key(db, clinic, note=payload.note, by=current_user)


@router.get("/installed/chairs", response_model=installed_chairs_out)
async def chair_choices(clinic_id: UUID, current_user: Users = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    """The chairs and dentists in the dental system now, the CRM's calendars, and what is chosen."""
    clinic = await require_clinic_access(db, current_user.id, clinic_id)
    return await installed_settings.chair_choices(db, clinic)


@router.put("/installed/chairs", response_model=installed_chairs_saved_out)
async def save_chairs(clinic_id: UUID, payload: installed_chairs_in, current_user: Users = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    """Which calendar each chair books onto, and the dentist on each calendar's bookings. The
    first save starts the clinic's first load."""
    clinic = await require_clinic_manage(db, current_user.id, clinic_id)
    return await installed_settings.save_chairs(db, clinic, chairs=payload.chosen(), dentists=payload.dentists,
                                                by=current_user)
