from __future__ import annotations

import logging
from uuid import UUID

from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.controllers.billing.dependencies import get_toroforge_funding_service
from app.controllers.billing.errors import raise_funding_http_error
from app.infrastructure.database import get_db
from app.models.entities import Users
from app.schemas.api import toroforge_funding_fee_out, toroforge_wallet_deposit_verify_request, toroforge_wallet_funding_cancel_by_link_request, toroforge_wallet_funding_cancel_response, toroforge_wallet_deposit_verify_response, toroforge_wallet_funding_initialize_request, toroforge_wallet_funding_initialize_response
from app.security.oauth2 import get_current_user
from app.security.wallet_access import get_wallet_for_access_check, require_wallet_funding_access
from app.services.audit_logs import person
from app.services.billing import funding_fees, top_up_confirmation
from app.services.billing.funding_service import ToroForgeFundingService

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/toroforge",
    tags=["ToroForge Funding"],
)


@router.post(
    "/wallets/{wallet_id}/funding",
    status_code=status.HTTP_201_CREATED,
    response_model=toroforge_wallet_funding_initialize_response,
)
async def initialize_wallet_funding(
    wallet_id: UUID,
    payload: toroforge_wallet_funding_initialize_request,
    request: Request,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    funding_service: ToroForgeFundingService = Depends(get_toroforge_funding_service),
):
    wallet = await get_wallet_for_access_check(db=db, wallet_id=wallet_id)
    await require_wallet_funding_access(db=db, user_id=current_user.id, wallet=wallet)

    log_ctx = {
        "request_id": getattr(request.state, "request_id", None),
        "user_id": str(current_user.id),
        "wallet_id": str(wallet_id),
        "idempotency_key": idempotency_key,
        "currency": payload.currency.strip().upper(),
        "payment_type": payload.payment_type,
    }
    logger.info("ToroForge wallet funding initialize requested", extra=log_ctx)

    try:
        result = await funding_service.initialize_wallet_funding(
            wallet_id=wallet_id,
            request_id=idempotency_key,
            amount=payload.amount,
            currency=payload.currency,
            payment_type=payload.payment_type,
            success_url=payload.success_url,
            cancel_url=payload.cancel_url,
            token=payload.token,
            payer_name=payload.payer_name,
            payer_address=payload.payer_address,
            payer_city=payload.payer_city,
            payer_state=payload.payer_state,
            payer_country=payload.payer_country,
            payer_zipcode=payload.payer_zipcode,
            payer_phone=payload.payer_phone,
            description=payload.description,
            started_by=person(current_user),
        )
    except Exception as exc:
        logger.exception("ToroForge wallet funding initialize failed", extra=log_ctx)
        raise_funding_http_error(exc)

    logger.info(
        "ToroForge wallet funding initialize completed",
        extra={
            **log_ctx,
            "payment_transaction_id": result.get("payment_transaction_id"),
            "external_payment_id": result.get("external_payment_id"),
        },
    )
    return result


@router.get(
    "/wallets/{wallet_id}/funding/fee",
    response_model=toroforge_funding_fee_out,
)
async def funding_fee_quote(
    wallet_id: UUID,
    amount: str = Query(min_length=1, max_length=32),
    payment_type: Literal["card", "bank"] = Query(),
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """FumiSync's fee on a top-up of `amount`, to show before it starts (owner, 2026-12-09)."""
    wallet = await get_wallet_for_access_check(db=db, wallet_id=wallet_id)
    await require_wallet_funding_access(db=db, user_id=current_user.id, wallet=wallet)
    try:
        return funding_fees.quote(amount=amount, payment_type=payment_type, currency=wallet.currency)
    except Exception as exc:
        raise_funding_http_error(exc)


@router.post(
    "/wallets/{wallet_id}/funding/{payment_transaction_id}/verify-deposit",
    status_code=status.HTTP_200_OK,
    response_model=toroforge_wallet_deposit_verify_response,
)
async def verify_wallet_deposit(
    wallet_id: UUID,
    payment_transaction_id: UUID,
    payload: toroforge_wallet_deposit_verify_request,
    request: Request,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    funding_service: ToroForgeFundingService = Depends(get_toroforge_funding_service),
):
    wallet = await get_wallet_for_access_check(db=db, wallet_id=wallet_id)
    await require_wallet_funding_access(db=db, user_id=current_user.id, wallet=wallet)

    log_ctx = {
        "request_id": getattr(request.state, "request_id", None),
        "user_id": str(current_user.id),
        "wallet_id": str(wallet_id),
        "payment_transaction_id": str(payment_transaction_id),
        "txid": payload.txid.strip(),
    }
    logger.info("ToroForge wallet deposit verification requested", extra=log_ctx)

    try:
        result = await funding_service.verify_wallet_deposit(
            wallet_id=wallet_id,
            payment_transaction_id=payment_transaction_id,
            txid=payload.txid,
            checked_by=person(current_user),
        )
    except Exception as exc:
        logger.exception("ToroForge wallet deposit verification failed", extra=log_ctx)
        raise_funding_http_error(exc)

    logger.info(
        "ToroForge wallet deposit verification completed",
        extra={**log_ctx, "new_cached_balance_minor": result.get("new_cached_balance_minor")},
    )
    return result


# What cancelling came to (top_up_confirmation.cancel) -> the page's outcome, and its message.
# "No money was taken" is said only on ToroForge's own answer (review, 2026-12-17). When ToroForge
# could not be asked the page gets "pending", the outcome it already shows as "Not cancelled yet".
CANCEL_ANSWERS = {
    top_up_confirmation.CANCELLED_NOW: ("cancelled", "Top-up cancelled; no money was taken"),
    top_up_confirmation.ADDED: ("added", "ToroForge already had this payment, so it was added to the wallet"),
    top_up_confirmation.STILL_PENDING: ("pending", "ToroForge may already have this payment, so it was not "
                                                   "cancelled; FumiSync keeps checking it"),
    top_up_confirmation.UNCONFIRMED: ("pending", "Your checkout is closed, but ToroForge could not be reached to "
                                                 "confirm that no payment was made, so the top-up is not cancelled "
                                                 "yet. FumiSync keeps asking: it is cancelled as soon as ToroForge "
                                                 "confirms nothing was paid, and added if something was. Please "
                                                 "wait for that before trying again."),
}


def cancel_answer(payment_transaction_id: UUID, outcome: str) -> toroforge_wallet_funding_cancel_response:
    shown, message = CANCEL_ANSWERS[outcome]
    return toroforge_wallet_funding_cancel_response(
        payment_transaction_id=payment_transaction_id, outcome=shown, message=message)


@router.post(
    "/wallets/{wallet_id}/funding/{payment_transaction_id}/cancel",
    status_code=status.HTTP_200_OK,
    response_model=toroforge_wallet_funding_cancel_response,
)
async def cancel_wallet_funding(
    wallet_id: UUID,
    payment_transaction_id: UUID,
    request: Request,
    current_user: Users = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    funding_service: ToroForgeFundingService = Depends(get_toroforge_funding_service),
):
    """The payer pressed cancel on ToroForge's checkout page (billing.top_up_confirmation.cancel).
    Only whoever started the top-up may cancel it (403 otherwise); 404 for one not in this wallet."""
    wallet = await get_wallet_for_access_check(db=db, wallet_id=wallet_id)
    await require_wallet_funding_access(db=db, user_id=current_user.id, wallet=wallet)
    log_ctx = {
        "request_id": getattr(request.state, "request_id", None),
        "user_id": str(current_user.id),
        "wallet_id": str(wallet_id),
        "payment_transaction_id": str(payment_transaction_id),
    }
    outcome = await top_up_confirmation.cancel(db, payment_transaction_id, funding_service.payment_client,
                                               wallet_id=wallet_id, by=current_user)
    logger.info("ToroForge wallet top-up cancel answered", extra={**log_ctx, "outcome": outcome})
    return cancel_answer(payment_transaction_id, outcome)


@router.post(
    "/funding/{payment_transaction_id}/cancel-by-link",
    status_code=status.HTTP_200_OK,
    response_model=toroforge_wallet_funding_cancel_response,
)
async def cancel_wallet_funding_by_link(
    payment_transaction_id: UUID,
    payload: toroforge_wallet_funding_cancel_by_link_request,
    request: Request,
    db: AsyncSession = Depends(get_db),
    funding_service: ToroForgeFundingService = Depends(get_toroforge_funding_service),
):
    """The cancel page, with the key its link carries: no login needed, since the tab ToroForge's
    checkout brings the payer back to may not have one (billing.top_up_confirmation.cancel_by_link).
    Same rules and outcomes as the route above; 404 for a wrong key or an unknown top-up alike."""
    log_ctx = {"request_id": getattr(request.state, "request_id", None),
               "payment_transaction_id": str(payment_transaction_id)}
    outcome = await top_up_confirmation.cancel_by_link(db, payment_transaction_id, payload.key,
                                                       funding_service.payment_client)
    logger.info("ToroForge wallet top-up cancel by link answered", extra={**log_ctx, "outcome": outcome})
    return cancel_answer(payment_transaction_id, outcome)
