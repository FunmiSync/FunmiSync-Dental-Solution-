"""ToroForge's KYC check for a wallet (owner, 2026-12-10).

    GET {connectw_url}/api/verified/project/{address}/check-kyc    headers: admin, adminpwd

The check that goes with ToroForge's project-verify page, where FumiSync sends a wallet's owner
(services.billing.kyc_service). It replaced check_address_kyc on the payment gateway, which still
answered "Invalid address." for a treasury this check found verified; and before that ConnectW's
/api/verified/check-kyc, which answers 403 Forbidden to every call since 2026-12-09.

Its answers (seen live, 2026-12-10), each with HTTP 200:
    {"result": true, "verified": true, "provider": "yativo"}
    {"result": false, "verified": false, "reason": "user not verfied on any provider"}
    {"result": false, "error": "Invalid address."}
    {"result": false, "error": "Invalid admin credentials."}
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.exceptions import ToroForgeAuthError, ToroForgeValidationError


class ToroForgeKYCClient:
    def __init__(self, client: ToroForgeClient) -> None:
        self.client = client

    async def check_address_verified(self, *, address: str) -> dict[str, Any]:
        """Whether the wallet's owner passed KYC, and the KYC provider that says so."""
        normalized_address = address.strip()
        if not normalized_address:
            raise ToroForgeValidationError("address is required")

        config = self.client.config
        data = await self.client.request_json(
            method="GET",
            path=f"/api/verified/project/{quote(normalized_address, safe='')}/check-kyc",
            json_body=None,
            headers={"admin": config.admin, "adminpwd": config.adminpwd},
            base_url=config.connectw_url,
        )
        return verification_from(data)


def verification_from(data: dict[str, Any]) -> dict[str, Any]:
    """The check's answer as {"verified", "provider"}.

    Verified when ToroForge says so, whichever KYC provider checked the person (owner,
    2026-12-10): ToroForge holds the money, and its project-verify page is where they were sent.
    Anything else is an error, never a quiet "no" or "yes": ToroForge answers its own errors
    with HTTP 200, so a wrong admin login read as "not verified" would show every wallet
    unverified with nobody told, and a contradictory answer read as "yes" would open a wallet."""
    if data.get("verified") is True and data.get("result") is True:
        provider = data.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ToroForgeValidationError("ToroForge check-kyc returned an invalid provider field")
        return {"verified": True, "provider": (provider or "").strip() or None}

    if data.get("verified") is False:
        return {"verified": False, "provider": None}

    error = str(data.get("error") or data.get("message") or "").strip()
    if "admin credentials" in error.lower():
        raise ToroForgeAuthError("ToroForge refused the project's admin login for check-kyc "
                                 "(TOROFORGE_ADMIN, TOROFORGE_ADMINPWD)")
    raise ToroForgeValidationError(f"ToroForge check-kyc failed: {error or 'unexpected answer'}")
