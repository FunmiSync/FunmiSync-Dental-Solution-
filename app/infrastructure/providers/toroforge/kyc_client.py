from __future__ import annotations
from typing import Any
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.infrastructure.providers.toroforge.client import ToroForgeClient

# The currencies ToroForge's KYC check knows (docs: KYC Verification, "Check KYC status").
KYC_CURRENCIES = frozenset({"NGN", "USD", "EUR", "GBP", "KSH", "ZAR", "EGP"})


class ToroForgeKYCClient:
    def __init__(self, client: ToroForgeClient) -> None:
        self.client = client

    async def check_address_verified(
            self,
            *,
            address: str,
            currency: str,
    ) -> dict[str, Any]:
        """Whether the address passed KYC for `currency`, and the KYC provider that says so.

        ToroForge's documented check (docs: KYC Verification, "Check KYC status"): op
        check_address_kyc on the payment gateway, with the project's admin headers. It
        replaced ConnectW's /api/verified/check-kyc, which since 2026-12-09 answers
        403 Forbidden to every call, whatever the address or headers."""
        normalized_address = address.strip()
        if not normalized_address:
            raise ToroForgeValidationError("address is required")
        code = currency.strip().upper()
        if code not in KYC_CURRENCIES:
            raise ToroForgeValidationError(f"ToroForge KYC does not cover currency {code or '(none)'}")

        config = self.client.config
        data = await self.client.call_read(
            method="POST",
            path="/api/payment/toro/",
            op="check_address_kyc",
            params=[
                {"name": "address", "value": normalized_address},
                {"name": "currency", "value": code},
            ],
            headers={"admin": config.admin, "adminpwd": config.adminpwd},
            base_url=config.payment_url,
        )
        return verification_from(data, currency=code)


def verification_from(data: dict[str, Any], *, currency: str) -> dict[str, Any]:
    """check_address_kyc's answer as {"verified", "provider"}.

    Verified only when ToroForge names a KYC provider for the wallet's own currency: the answer
    has one field per currency ("usd", "ngn", ...), empty where no KYC was done in it, so KYC
    done in naira (a BVN) does not open a dollar wallet. Every other answer is "not verified",
    never "verified": a wrong "no" only waits for the next check, a wrong "yes" would open the
    wallet's money."""
    if data.get("result") is True:
        provider = data.get(currency.lower())
        if provider is not None and not isinstance(provider, str):
            raise ToroForgeValidationError(f"ToroForge check_address_kyc returned an invalid {currency} field")
        provider = (provider or "").strip() or None
        return {"verified": provider is not None, "provider": provider}

    if data.get("verified") is False:  # the documented "Unverified" answer
        return {"verified": False, "provider": None}

    error = str(data.get("error") or data.get("message") or "").strip()
    # Not in the docs. Seen 2026-12-09 for addresses with no KYC done yet: our own wallets, and
    # the docs' own Level 2 example address, while the docs' verified example answered result true.
    if error.lower().rstrip(".") == "invalid address":
        return {"verified": False, "provider": None}
    raise ToroForgeValidationError(f"ToroForge check_address_kyc failed: {error or 'unexpected answer'}")
