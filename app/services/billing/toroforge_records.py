"""ToroForge's replies about a top-up, read as they really come.

ToroForge's docs never showed a reply, and our first reading of them was wrong. These rules come
from real top-ups (2026-12-10, both by card through Stripe):

- starting a payment (paymentinitialize) answers with its id as "txid", next to the checkout
  "url" (the docs' "TX_ID" is still read);
- looking it up (getfiattransactions_txid) answers "result": false even when it found it ("...
  has been queried"), so its records are read whatever "result" says;
- unpaid ($5.00, exchange 0): TX_StatusID, TX_Approved and TX_PaidAmount are 0, there is no chain
  transaction, and TX_Amount and TX_Fee are in cents (657.5 and 157.5);
- paid ($3.00, exchange 72, which mints the money into FumiSync's project wallet): none of those
  three fields at all, TX_AmountToken 0, TX_Amount and TX_Fee in dollars (4.56 and 1.5468), and
  the chain transaction in TX_ChainTXID (ChainTXID empty).

So a record is paid when it names its chain transaction (paid), and that alone adds nothing: the
money is proven by Toronet's line for that transaction into the project wallet, of at least what
ToroForge was asked for (arrival). Only then is the customer's balance credited
(funding_service.record_verified_funding_success). Every customer's money lands in the one
project wallet, so its balance cannot say whose payment arrived; the payment's own line must.
"""
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any

# A sign of payment in each on an unpaid record; all of them 0 is an unpaid payment.
PAID_FIELDS = ("TX_StatusID", "TX_Approved", "TX_PaidAmount")
# Where a record names the chain transaction that minted its money (the paid one used the second).
CHAIN_FIELDS = ("TX_ChainTXID", "ChainTXID")
CENT = Decimal("0.01")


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


def chain_hash(record: Any) -> str | None:
    """The chain transaction a record names (in lower case), or None: not minted yet."""
    if not isinstance(record, dict):
        return None
    for field in CHAIN_FIELDS:
        value = record.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def paid(record: Any) -> bool:
    """ToroForge says the payment was made and minted: its record names the chain transaction.
    Its word only: nothing is credited before Toronet shows that transaction's money (arrival)."""
    return chain_hash(record) is not None


def _dollars(value: Any) -> Decimal | None:
    """A JSON amount as ToroForge and Toronet send it (a number, or text), or None if it isn't one."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        amount = Decimal(str(value).strip())
    except ArithmeticError:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def arrival(rows: Any, *, chain_hash: str, address: str, currency: str, at_least_minor: int) -> dict | None:
    """Toronet's line for this chain transaction, into this address, of at least at_least_minor
    (in the currency's whole units, rounded down to the cent), or None: the money is not there.
    rows: Toronet's history of the address (ToroForgePaymentClient.get_address_history)."""
    want_hash, want_address = (chain_hash or "").strip().lower(), (address or "").strip().lower()
    if not want_hash or not want_address or not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("EV_Hash") or "").strip().lower() != want_hash:
            continue
        if str(row.get("EV_To") or "").strip().lower() != want_address:
            continue
        value = _dollars(row.get("EV_Value"))
        if value is None or int((value / CENT).to_integral_value(rounding=ROUND_DOWN)) < at_least_minor:
            continue
        return row
    return None


def processing_fee_minor(record: Any, line: Any) -> int | None:
    """ToroForge's own fee (TX_Fee) in cents, rounded as a card is charged, or None when it can't
    be told. Its unit changed between records (cents, then dollars), so the record must add up:
    its card charge (TX_Amount) less its fee is what Toronet shows arrived (line), in dollars or in
    cents. The receipt leaves a fee it can't tell out of its total, and says so."""
    if not isinstance(record, dict) or not isinstance(line, dict):
        return None
    charge, fee, arrived = _dollars(record.get("TX_Amount")), _dollars(record.get("TX_Fee")), _dollars(line.get("EV_Value"))
    if charge is None or fee is None or not arrived:
        return None
    arrived = arrived.quantize(CENT, rounding=ROUND_HALF_UP)
    if (charge - fee).quantize(CENT, rounding=ROUND_HALF_UP) == arrived:
        return int((fee / CENT).quantize(Decimal(1), rounding=ROUND_HALF_UP))  # dollars
    if ((charge - fee) / 100).quantize(CENT, rounding=ROUND_HALF_UP) == arrived:
        return int(fee.quantize(Decimal(1), rounding=ROUND_HALF_UP))  # cents
    return None
