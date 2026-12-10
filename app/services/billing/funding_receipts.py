"""A top-up's receipt, and the notices about it (owner, 2026-12-10).

- Whoever started the top-up gets its receipt by email, with a PDF of it attached
  (emails.messages.funding_receipt). Nobody else gets the email.
- Everyone else who can see the wallet gets a notice in the bell: "The DSO's wallet was topped
  up with $500.00 by Tola Adeyemi." The DSO's wallet: the DSO's team. A stand-alone clinic's
  wallet: the clinic's team (as security.wallet_access lets them view it).
- A top-up that fails sends nothing.

The receipt shows the total paid: what went into the wallet, FumiSync's fee, and ToroForge's
processing fee, which the customer pays on ToroForge's payment page. ToroForge's payment record
reports that fee (TX_Fee); funding_service saves it on the payment (provider_fee_minor), for the
accounts. A record without it makes a receipt that says so, and leaves it out of the total.

funding_service.record_verified_funding_success calls tell() in the transaction that credits the
wallet, so the receipt is saved with the money; it commits, then rings the email worker. A top-up
is credited once (that path returns early when it already was), so it is told once.
"""
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

from app.config import settings
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import Dso, PaymentTransaction, RegisteredClinics, UserNotification, Users, Wallet
from app.services import account_emails
from app.services.audit_logs import wallet_label
from app.services.billing.money import checked_decimal, currency_decimals
from app.services.billing_service import money_from_minor
from app.services.clinic_notices import dso_team
from app.services.clinic_time import zone
from app.services.sync_alerts import clinic_team

logger = logging.getLogger(__name__)

KIND = "wallet_topped_up"
METHODS = {"card": "Card", "bank": "Bank transfer"}
# A receipt waits this long for email to work (EMAIL_FROM unset, the server down), then is dropped.
RECEIPT_DEADLINE = timedelta(days=7)


def reported_fee_minor(record, currency: str) -> int | None:
    """ToroForge's processing fee in its payment record (TX_Fee), in minor units (cents); None when
    the record has none, or not a readable amount. Rounded to the cent, as a card is charged."""
    value = record.get("TX_Fee") if isinstance(record, dict) else None
    if value is None:
        return None
    try:  # blank or not a number: checked_decimal refuses it
        fee = checked_decimal(value, allow_zero=True) * (Decimal(10) ** currency_decimals(currency))
        return int(fee.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (ToroForgeValidationError, InvalidOperation, ValueError):
        return None


def shown(amount_minor: int, currency: str) -> str:
    """Money as a receipt shows it, always with its cents: $500.00, 1,250.00 NGN."""
    amount = f"{money_from_minor(amount_minor=amount_minor, currency=currency):,}"
    return f"${amount}" if currency.strip().upper() == "USD" else f"{amount} {currency.strip().upper()}"


def total_paid_minor(payment: PaymentTransaction) -> int:
    """What the customer paid in all: the top-up, our fee, and ToroForge's fee when it reported it."""
    return payment.amount_minor + (payment.fee_minor or 0) + (payment.provider_fee_minor or 0)


async def tell(db, *, payment: PaymentTransaction, wallet: Wallet) -> bool:
    """Save the payer's receipt email and the team's notices in the caller's transaction, under a
    savepoint: should anything here fail, only this is undone, and the wallet is still credited.
    Returns whether an email was queued (the caller rings the worker after its commit)."""
    await db.flush()  # the money first: an error there is the caller's, and must stop it
    try:
        async with db.begin_nested():
            return await _tell(db, payment=payment, wallet=wallet)
    except Exception:
        logger.exception("Could not save a top-up's receipt and notices; the wallet is credited all the same",
                         extra={"payment_transaction_id": str(payment.id)})
        return False


async def _tell(db, *, payment: PaymentTransaction, wallet: Wallet) -> bool:
    if wallet.clinic_id is None and wallet.dso_id is None:
        return False  # a wallet of no one: nobody to tell (wallet_access refuses to fund one)
    payer = await db.get(Users, payment.started_by_user_id) if payment.started_by_user_id else None
    payer_name = (payer.full_name or payer.email) if payer is not None else None
    amount = shown(payment.amount_minor, payment.currency)
    # A stand-alone clinic's wallet, or the DSO's (a clinic under a DSO is never topped up).
    clinic = await db.get(RegisteredClinics, wallet.clinic_id) if wallet.clinic_id else None

    label = await wallet_label(db, wallet)
    words = f"{label[:1].upper()}{label[1:]} was topped up with {amount}" + (f" by {payer_name}." if payer_name else ".")
    team = await clinic_team(db, clinic) if clinic is not None else await dso_team(db, wallet.dso_id)
    for user in team:
        if payer is not None and user.id == payer.id:
            continue  # the payer has the receipt
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=KIND, message=words,
                                clinic_id=clinic.id if clinic is not None else None,
                                dso_id=wallet.dso_id if clinic is None else None))

    if payer is None or not payer.is_active or not payer.email:
        return False
    await account_emails.queue(db, to=payer.email, kind="funding_receipt",
                               data=await receipt(db, payment=payment, wallet=wallet, clinic=clinic, payer=payer),
                               expires_at=datetime.now(timezone.utc) + RECEIPT_DEADLINE)
    return True


async def receipt(db, *, payment: PaymentTransaction, wallet: Wallet, clinic: RegisteredClinics | None,
                  payer: Users) -> dict:
    """What the receipt email and its PDF show, ready to print. Times are in the clinic's own
    time zone; a DSO has none, so its receipts are in UTC."""
    currency = payment.currency
    paid = (payment.succeeded_at or datetime.now(timezone.utc)).astimezone(
        zone(clinic.clinic_timezone if clinic is not None else None))
    if clinic is not None:
        wallet_name, wallet_kind = clinic.clinic_name, "Clinic wallet"
    else:
        wallet_name, wallet_kind = (await db.get(Dso, wallet.dso_id)).name, "DSO wallet"
    return {
        "name": payer.full_name or payer.email,
        "email": payer.email,
        "receipt_number": str(payment.id),
        "paid_on": f"{paid.day} {paid:%B %Y}",
        "paid_at": f"{paid.day} {paid:%b %Y}, {paid:%H:%M} {paid.tzname() or 'UTC'}",
        "method": METHODS.get((payment.details or {}).get("payment_type"), "Online payment"),
        "wallet": wallet_name,
        "wallet_kind": wallet_kind,
        "amount": shown(payment.amount_minor, currency),
        "fee": shown(payment.fee_minor or 0, currency),
        "processing_fee": (shown(payment.provider_fee_minor, currency)
                           if payment.provider_fee_minor is not None else None),
        "total": shown(total_paid_minor(payment), currency),
        "balance_after": shown(wallet.cached_balance_minor, currency),
        "reference": payment.external_payment_id,
        "link": settings.frontend_base_url,
    }
