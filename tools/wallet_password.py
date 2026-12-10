"""Give a wallet a new password: our team only.

The wallets are custodial: customers never hold a wallet's password. FumiSync makes it, keeps
it encrypted and uses it for them. It is shown once, for KYC (POST /kyc), and replaced
automatically as soon as the KYC status check hears that KYC is verified. No route on the
internet can change it. Use this when a password must change for another reason, for example
because it may have leaked. Every rotation is written to the wallet's audit log, with who ran
it and why. The new password is never printed.

    .venv/bin/python -m tools.wallet_password rotate <wallet_id> --by "Funmi" --note "may have leaked"

If ToroForge does not answer, nothing is sent again until it is settled: see
`python -m tools.stuck_operations list` (action wallet_password_rotation).
"""
import argparse
import asyncio
import sys
from uuid import UUID

from app.infrastructure.database import AsyncSessionLocal, engine
from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.config import get_toroforge_config
from app.infrastructure.providers.toroforge.keystore_client import ToroForgeKeyStoreClient
from app.infrastructure.providers.toroforge.tns_client import ToroForgeTNSClient
from app.services.billing.wallet_service import ToroForgeWalletService


async def rotate(db, wallets: ToroForgeWalletService, wallet_id: UUID, *, by: str, note: str) -> str:
    await wallets.update_wallet_password(wallet_id=wallet_id, source="tools", why={"by": by, "note": note})
    return f"Wallet {wallet_id} has a new password, saved encrypted. Recorded in its audit log as done by {by}."


async def run_rotate(args) -> int:
    client = ToroForgeClient(config=get_toroforge_config(), breaker=ToroForgeClient.toroforge_breaker)
    try:
        async with AsyncSessionLocal() as db:
            wallets = ToroForgeWalletService(db, ToroForgeKeyStoreClient(client), ToroForgeTNSClient(client))
            try:
                print(await rotate(db, wallets, args.wallet_id, by=args.by, note=args.note))
            except Exception as exc:
                print(f"Not rotated: {type(exc).__name__}: {exc}")
                return 1
    finally:
        await client.aclose()
        await engine.dispose()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Give a wallet a new password (our team only).")
    commands = parser.add_subparsers(dest="command", required=True)
    rotate_command = commands.add_parser("rotate", help="give one wallet a new password")
    rotate_command.add_argument("wallet_id", type=UUID)
    rotate_command.add_argument("--by", required=True, help="who is doing this, for the audit log")
    rotate_command.add_argument("--note", required=True, help="why, for the audit log")
    rotate_command.add_argument("--yes", action="store_true", help="skip the confirmation question")
    args = parser.parse_args(argv)

    if not args.yes:
        answer = input(f"Give wallet {args.wallet_id} a new password, as {args.by}? Type 'yes' to continue: ")
        if answer.strip().lower() != "yes":
            print("Cancelled; nothing changed.")
            return 1
    return asyncio.run(run_rotate(args))


if __name__ == "__main__":
    sys.exit(main())
