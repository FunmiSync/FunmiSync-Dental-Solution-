"""ToroForge's replies about a top-up, read as they really come.

ToroForge's docs never showed a reply, and our first reading of them was wrong. These rules come
from a real top-up (2026-12-10: $5.00 by card through Stripe, started and not paid):

- starting a payment (paymentinitialize) answers with its id as "txid", next to the checkout
  "url" (the docs' "TX_ID" is still read);
- looking it up (getfiattransactions_txid) answers "result": false even when it found it ("...
  has been queried"), so its records are read whatever "result" says;
- a record's TX_AmountToken is what is minted into the address paid, in whole units (5 for $5.00).
  TX_Amount and TX_Fee are Stripe's: the card charge and its processing fee, in cents (657.5 and
  157.5);
- unpaid, TX_StatusID, TX_Approved and TX_PaidAmount are 0 and there is no chain transaction.

A paid record has not been seen yet, so paid() asks for both: a chain transaction (the money was
minted into FumiSync's project wallet) and every sign of payment above 0. Only then is the
customer's balance credited (funding_service.record_verified_funding_success).
"""
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.services.billing.money import checked_decimal, to_amount_minor

# A sign of payment in each; all of them empty or 0 is an unpaid payment.
PAID_FIELDS = ("TX_StatusID", "TX_Approved", "TX_PaidAmount")
CHAIN_FIELDS = ("ChainTXID", "TX_ChainTXID")


def _text_id(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def start_txid(reply: Any) -> str | None:
    """The payment's id in ToroForge's answer to starting it: "txid" (or the docs' "TX_ID"), at the
    top or in its "data" or "matched_record"."""
    if not isinstance(reply, dict):
        return None
    for place in (reply, reply.get("data"), reply.get("matched_record")):
        if isinstance(place, list):
            place = next((item for item in place if isinstance(item, dict)), None)
        if isinstance(place, dict):
            found = _text_id(place.get("txid")) or _text_id(place.get("TX_ID"))
            if found:
                return found
    return None


def answered(answer: Any) -> bool:
    """A lookup ToroForge really answered: its records come as a list, empty when it found none.
    A reply without one (an error message while its API is down) says nothing about the payment,
    so nothing may be decided on it: it is asked again later."""
    return isinstance(answer, dict) and isinstance(answer.get("data"), list)


def records(answer: Any) -> list[dict]:
    """The payment records in a lookup's answer, whatever its "result" says."""
    data = answer.get("data") if isinstance(answer, dict) else None
    return [record for record in data if isinstance(record, dict)] if isinstance(data, list) else []


def wallet_amount_minor(record: dict, currency: str) -> int | None:
    """What the payment puts into the wallet (TX_AmountToken), in minor units; None when missing or
    not an exact amount. Never TX_Amount: that is the card charge, fee included, in cents."""
    value = record.get("TX_AmountToken") if isinstance(record, dict) else None
    if value is None:
        return None
    try:
        return to_amount_minor(amount=checked_decimal(value), currency=currency)
    except ToroForgeValidationError:
        return None


def processing_fee_minor(record: Any) -> int | None:
    """ToroForge's processing fee (TX_Fee), already in minor units (cents), rounded to the cent as
    a card is charged; None when missing or not a readable amount."""
    value = record.get("TX_Fee") if isinstance(record, dict) else None
    if value is None:
        return None
    try:
        return int(checked_decimal(value, allow_zero=True).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except ToroForgeValidationError:
        return None


def unpaid(record: dict) -> bool:
    """ToroForge says nobody has paid it: every sign of payment present and empty. A record missing
    one of them is not called unpaid, so nothing is expired on a guess."""
    if not isinstance(record, dict) or any(field not in record for field in PAID_FIELDS):
        return False
    try:
        if any(Decimal(str(record[field] or 0)) != 0 for field in PAID_FIELDS):
            return False
    except ArithmeticError:
        return False
    return not any(record.get(field) for field in CHAIN_FIELDS)


def paid(record: dict) -> bool:
    """ToroForge shows the payment made and its money on chain: a top-up is credited on this alone
    (owner, 2026-12-10). Every customer's money is in FumiSync's one project wallet, so that
    wallet's balance cannot say whose payment arrived; the payment's own record must.

    The chain transaction that minted the money into the project wallet must be there, and all
    three signs of payment must be there and above zero (approved, a status past 0, an amount
    paid): a field ToroForge leaves out is no proof, so the record waits. Nothing is credited on
    a guess. Only unpaid records have been seen so far (they carry all three fields), so the first
    real paid top-up confirms these fields."""
    if not isinstance(record, dict) or not any(record.get(field) for field in CHAIN_FIELDS):
        return False
    try:
        return all(field in record and Decimal(str(record[field] or 0)) > 0 for field in PAID_FIELDS)
    except ArithmeticError:
        return False
