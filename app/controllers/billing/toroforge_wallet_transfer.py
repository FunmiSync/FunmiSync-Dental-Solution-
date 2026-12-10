"""A DSO sends money to one of its clinics' wallets: a move in FumiSync's ledger, done at once
(billing.wallet_transfer_service). 201 with the transfer; the same Idempotency-Key answers with it again."""
from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Header, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.controllers.billing.errors import raise_wallet_transfer_http_error
from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import toroforge_wallet_transfer_request, toroforge_wallet_transfer_response
from app.security.oauth2 import get_current_user
from app.security.rbac import require_dso_manage
from app.services.billing.wallet_transfer_service import WalletTransferService

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/toroforge",
    tags=["ToroForge Wallet Transfers"],
)


@router.post(
    "/dsos/{dso_id}/clinics/{clinic_id}/wallet-transfer",
    status_code=status.HTTP_201_CREATED,
    response_model=toroforge_wallet_transfer_response,
)
async def transfer_from_dso_to_clinic(
    dso_id: UUID,
    clinic_id: UUID,
    payload: toroforge_wallet_transfer_request,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
):
    await require_dso_manage(db=db, user_id=current_user.id, dso_id=dso_id)
    try:
        return await WalletTransferService(db).transfer_from_dso_to_clinic(
            dso_id=dso_id,
            clinic_id=clinic_id,
            to_address=payload.to_address,
            amount=payload.amount,
            currency=payload.currency,
            idempotency_key=idempotency_key,
            initiated_by_user_id=current_user.id,
        )
    except Exception as exc:
        logger.warning("A DSO's transfer to a clinic was refused or failed",
                       extra={"dso_id": str(dso_id), "clinic_id": str(clinic_id)}, exc_info=True)
        raise_wallet_transfer_http_error(exc)
