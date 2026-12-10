from dataclasses import dataclass
from uuid import UUID

@dataclass(frozen=True)
class ToroForgeProvisionWalletResult:
    wallet_id: UUID
    external_wallet_address: str 
    external_wallet_username: str
    # No password: the wallets are custodial. It stays encrypted with us; customers see it
    # only through POST /kyc, until KYC is verified.
