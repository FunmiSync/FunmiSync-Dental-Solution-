"""The clinic's webhook setup page: the URL and secret to paste into its CRM workflow.

The clinic's whole team sees it, secret included (the owner's decision of 2026-12-06); each
view is written to the clinic's log. Rotating the secret is a settings change: admins and
managers only (controllers.workspaces.clinic_settings). No DSO role opens it.
"""
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import webhook_config_out
from app.security.oauth2 import get_current_user
from app.security.rbac import require_clinic_access
from app.services.crm_webhook_service import show_webhook_config

router= APIRouter(
    prefix= "/webhook",
    tags= ["WEBHOOK_CONFIG"]
    )


@router.get("/{clinic_id}/webhook-config", response_model= webhook_config_out)
async def get_clinic_webhook_config(clinic_id: UUID, current_user: Users = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    clinic = await require_clinic_access(db=db, user_id=current_user.id, clinic_id=clinic_id)
    return await show_webhook_config(db, clinic, viewer=current_user)
