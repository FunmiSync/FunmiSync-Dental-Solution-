"""Telling a clinic's team that money from their DSO reached the clinic's wallet (owner, 2026-12-10).

When a transfer from the DSO's wallet is credited to one of its clinics, everyone on that clinic's
team gets a notice in the bell: "Your DSO (Tola Adeyemi) sent $250.00 to Harbour's wallet." No email.

They are told when the money lands, never when it is sent. A transfer ToroForge does not confirm at
once waits, and may still fail: told at sending, the team would count money that never came. So the
notice is written where the clinic's wallet is credited, in the same transaction:
wallet_transfer_service.post_confirmed_transfer (ToroForge confirmed it at once, or the worker or our
team confirmed it later) and post_late_arrival (marked not sent, then found made after all). Each
credits a transfer once, so the team is told once.

The notice has the kind of a top-up's (funding_receipts.KIND, "wallet_topped_up"): money came into
a wallet the reader can see. The bell links it to the clinic's wallet.
"""
import logging
from uuid import uuid4

from app.models.entities import RegisteredClinics, UserNotification, Users, Wallet, WalletTransfer
from app.services.billing.funding_receipts import KIND, shown
from app.services.sync_alerts import clinic_team

logger = logging.getLogger(__name__)


async def tell_clinic(db, transfer: WalletTransfer, receiver: Wallet) -> None:
    """Add the notices to the caller's transaction, under a savepoint: should anything here fail,
    only the notices are undone, and the transfer is credited all the same."""
    await db.flush()  # the money first: an error there is the caller's, and must stop it
    try:
        async with db.begin_nested():
            await _tell(db, transfer, receiver)
    except Exception:
        logger.exception("Could not tell a clinic's team about money from its DSO; the transfer is credited all "
                         "the same", extra={"wallet_transfer_id": str(transfer.id)})


async def _tell(db, transfer: WalletTransfer, receiver: Wallet) -> None:
    clinic = await db.get(RegisteredClinics, receiver.clinic_id) if receiver.clinic_id else None
    if clinic is None:
        return
    sender = await db.get(Users, transfer.initiated_by_user_id) if transfer.initiated_by_user_id else None
    who = f"Your DSO ({sender.full_name or sender.email})" if sender is not None else "Your DSO"  # an account gone
    words = f"{who} sent {shown(transfer.amount_minor, transfer.currency)} to {clinic.clinic_name}'s wallet."
    for user in await clinic_team(db, clinic):
        if user.id == transfer.initiated_by_user_id:
            continue  # who sent it knows
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=KIND, clinic_id=clinic.id, message=words))
