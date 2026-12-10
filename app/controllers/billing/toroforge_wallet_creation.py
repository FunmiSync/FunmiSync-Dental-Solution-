"""Open a wallet: FumiSync issues it at once from a name (billing.wallet_service).

201 with the new wallet; 200 with the one the clinic or DSO already has (a retry never fails);
409 when another wallet has the name; 400 for a name that can't be used.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import toroforge_wallet_create_request, toroforge_wallet_create_response
from app.security.oauth2 import get_current_user
from app.security.rbac import require_dso_manage
from app.security.wallet_access import (
    require_dso_clinic_wallet_create_access,
    require_standalone_clinic_wallet_create_access,
)
from app.services.billing.wallet_service import OpenedWallet, WalletService

router = APIRouter(
    prefix="/toroforge",
    tags=["ToroForge Wallets"],
)


def _answer(opened: OpenedWallet, response: Response) -> dict:
    if not opened.created:
        response.status_code = status.HTTP_200_OK
    wallet = opened.wallet
    # None values are dropped by response_model_exclude_none on each route.
    return {"wallet_id": wallet.id, "scope_type": "clinic" if wallet.clinic_id else "dso",
            "clinic_id": wallet.clinic_id, "dso_id": wallet.dso_id, "name": wallet.name, "address": wallet.address,
            "status": wallet.status.value, "currency": wallet.currency}


@router.post(
    "/clinics/{clinic_id}/wallet",
    status_code=status.HTTP_201_CREATED,
    response_model=toroforge_wallet_create_response,
    response_model_exclude_none=True,
)
async def create_standalone_clinic_wallet(
    clinic_id: UUID,
    payload: toroforge_wallet_create_request,
    response: Response,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    clinic = await require_standalone_clinic_wallet_create_access(db=db, user_id=current_user.id, clinic_id=clinic_id)
    opened = await WalletService(db).open_clinic_wallet(clinic_id=clinic.id, name=payload.name,
                                                        by_user_id=current_user.id)
    return _answer(opened, response)


@router.post(
    "/dsos/{dso_id}/clinics/{clinic_id}/wallet",
    status_code=status.HTTP_201_CREATED,
    response_model=toroforge_wallet_create_response,
    response_model_exclude_none=True,
)
async def create_dso_clinic_wallet(
    dso_id: UUID,
    clinic_id: UUID,
    payload: toroforge_wallet_create_request,
    response: Response,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    clinic = await require_dso_clinic_wallet_create_access(db=db, user_id=current_user.id, dso_id=dso_id,
                                                           clinic_id=clinic_id)
    opened = await WalletService(db).open_clinic_wallet(clinic_id=clinic.id, name=payload.name,
                                                        by_user_id=current_user.id)
    return _answer(opened, response)


@router.post(
    "/dsos/{dso_id}/wallet",
    status_code=status.HTTP_201_CREATED,
    response_model=toroforge_wallet_create_response,
    response_model_exclude_none=True,
)
async def create_dso_treasury_wallet(
    dso_id: UUID,
    payload: toroforge_wallet_create_request,
    response: Response,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_dso_manage(db=db, user_id=current_user.id, dso_id=dso_id)
    opened = await WalletService(db).open_dso_wallet(dso_id=dso_id, name=payload.name, by_user_id=current_user.id)
    return _answer(opened, response)
