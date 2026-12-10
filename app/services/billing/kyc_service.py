"""KYC for a custodial wallet, and the one time its password is shown.

Customers never hold a wallet's password: FumiSync makes it when the wallet is created, keeps
it encrypted and uses it for them. ToroForge's KYC page needs it, so POST /kyc shows it to the
wallet's admins and managers while KYC is not done. The first status check that hears from
ToroForge that KYC is verified gives the wallet a new password, in that same request, and
saves the new password and "verified" together. From then on POST /kyc answers "already
verified" instead of showing it. Who looked, who was refused, and the verification are written
to the wallet's audit log.
"""
from __future__ import annotations
import logging
from typing import Any
from app.infrastructure.providers.toroforge.kyc_client import ToroForgeKYCClient
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import Users, Wallet
from uuid import UUID
from app.security.encryption import decode_secret
from app.services.audit_logs import person
from app.services.billing.wallet_service import ToroForgeWalletService, record_kyc_event
from app.services.errors import Conflict
from urllib.parse import quote
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

logger = logging.getLogger(__name__)

ALREADY_VERIFIED = "KYC has already been verified for this wallet"


class ToroForgeKYCService:
    def __init__(self, db: AsyncSession, kyc_client: ToroForgeKYCClient, *,
                 wallets: ToroForgeWalletService) -> None:
         self.db = db
         self.kyc_client = kyc_client
         self.wallets = wallets  # gives the wallet its new password once KYC is verified
      
    
    async def get_address_verification_status(
            self,
            *,
            address: str,
            currency: str,
    ) -> dict[str, Any]:
        
        log_ctx = {
            "address_suffix": self._mask_address(address),
        }


        logger.info("ToroForge address verification requested", extra=log_ctx)


        response = await self.kyc_client.check_address_verified(address=address, currency=currency)
       
        
        logger.info(
            "ToroForge address verification completed",
            extra={
                **log_ctx,
                "verified": response["verified"],
                "provider": response.get("provider"),
            },
        )

        return response
    

    async def check_wallet_kyc_status(self, *, wallet_id: UUID, checked_by: Users) -> tuple[dict[str, Any], bool]:
        """Ask ToroForge whether the wallet passed KYC. The first time it has, the wallet gets
        a new password before it counts as verified: the customer saw the old one, for KYC.
        If the new password cannot be saved (ToroForge does not answer), the wallet stays
        unverified and the error is raised; the next check tries again."""
        who = person(checked_by)  # read now: a failed provider call expires loaded rows
        wallet = await self.db.scalar(select(Wallet).filter(Wallet.id == wallet_id).limit(1))
        if not wallet:
            raise ToroForgeValidationError("Wallet not found")
        if not wallet.external_wallet_address:
            raise ToroForgeValidationError("Wallet has no external address")

        status = await self.get_address_verification_status(
            address=wallet.external_wallet_address, currency=wallet.currency
        )

        verified = bool(status["verified"])
        if verified:
            # The new password, "verified" and the log's "KYC verified" row, saved together.
            # Changes nothing once the wallet is verified (an earlier check, or one running now).
            await self.wallets.update_wallet_password(
                wallet_id=wallet.id, source="system", why={"reason": "kyc_verified"}, verified_by=who)
        elif wallet.kyc_verified:
            wallet.kyc_verified = False  # ToroForge withdrew it: KYC is open again
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return status, verified

    async def get_cached_wallet_kyc_status(self, *, wallet_id: UUID) -> bool:
        wallet = (
            await self.db.scalar(select(Wallet)
            .options(
                load_only(
                    Wallet.id,
                    Wallet.kyc_verified,
                )
            )
            .filter(Wallet.id == wallet_id).limit(1))
        )

        if not wallet:
            raise ToroForgeValidationError("Wallet not found")

        return bool(wallet.kyc_verified)
    
    

    async def get_wallet_kyc_link(self, *, wallet_id: UUID, requested_by: Users) -> tuple[str, str]:
        """ToroForge's KYC page for the wallet, and the password it asks for: the one time
        anyone outside FumiSync sees it. Once KYC is verified: Conflict, and nothing shown.
        Recorded either way. The caller has checked that the person may do the wallet's KYC."""
        who = person(requested_by)
        wallet = await self.db.scalar(select(Wallet).filter(Wallet.id == wallet_id).limit(1))

        if not wallet:
            raise ToroForgeValidationError("Wallet not found")

        if wallet.kyc_verified:
            await self.record_refused(wallet=wallet, by=requested_by, reason=ALREADY_VERIFIED)
            raise Conflict(ALREADY_VERIFIED)

        password = decode_secret(wallet.external_wallet_password_encrypted)
        
        if not wallet.external_wallet_address:
            raise ToroForgeValidationError("Wallet has no external address")
        
        if not password:
            raise ToroForgeValidationError("Wallet has no external password")
        
        address = wallet.external_wallet_address.strip()

        kyc_url = (
            f"{self.kyc_client.client.config.connectw_url.rstrip('/')}"
            f"/KYC/project-verify?address={quote(address)}"
        )

        await record_kyc_event(self.db, wallet, "kyc_started", by=who)
        await self.db.commit()
        return (kyc_url, password)

    async def record_refused(self, *, wallet: Wallet, by: Users, reason: str) -> None:
        """Someone asked for the wallet's KYC and was refused (not allowed, or already done)."""
        await record_kyc_event(self.db, wallet, "kyc_refused", by=person(by), status="refused", reason=reason)
        await self.db.commit()

    def _mask_address(self, address: str) -> str:
        normalized = address.strip()
        if len(normalized) <= 8:
            return normalized
        return normalized[-8:]

