"""A paid top-up as ToroForge and Toronet really describe it (not a test module: the tests share it).

The first real paid top-up, $3.00 by card at 22:21 UTC on 2026-12-10 (ToroForge's exchange 72, which
mints the money straight into FumiSync's project wallet), showed:

- ToroForge's record: TX_AmountToken 0; TX_Amount, the card charge, and TX_Fee, ToroForge's own
  fee, both in dollars (4.56 and 1.5468); no TX_StatusID, TX_Approved or TX_PaidAmount at all;
  ChainTXID empty, and TX_ChainTXID naming the chain transaction;
- Toronet's dollar history of the project wallet: that chain transaction (EV_Hash), into the
  project wallet (EV_To), of 3.0132 dollars (EV_Value): the card charge less ToroForge's fee. Our
  $3.01 (the top-up and our fee) with the cents the card charge was rounded up by.

The payer's details are left out, and the addresses and the hash are made up.
"""
from decimal import ROUND_HALF_UP, Decimal

CHAIN = "0x" + "c4" * 32  # the chain transaction ToroForge's record names
MINTER = "0x" + "77" * 20  # where ToroForge's money comes from on Toronet (not the zero address)
PAID_AT = "2026-12-10T22:21:38.000Z"


def card_charge(asked: str, toroforge_fee: str) -> Decimal:
    """What the card is charged: what ToroForge was asked for (the top-up with our fee) plus its
    own fee, rounded to the cent."""
    return (Decimal(asked) + Decimal(toroforge_fee)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def paid_record(*, address: str, asked: str = "3.01", toroforge_fee: str = "1.5468", txid: str = "TX1",
                chain: str = CHAIN, **changes) -> dict:
    """ToroForge's record of a top-up once paid, as its lookup shows it. asked: what ToroForge was
    asked to take, in dollars (the top-up with our fee)."""
    return {"TX_ID": txid, "TX_Address": address, "TX_Recorder": address, "TX_Time": PAID_AT,
            "TX_Currency": "usd", "TX_Token": "payment", "TX_Gateway": "stripe", "TX_Provider": "stripe",
            "TX_Amount": float(card_charge(asked, toroforge_fee)), "TX_Fee": float(Decimal(toroforge_fee)),
            "TX_AmountToken": 0, "TX_Exchange": 72, "TX_Commission": 0, "TX_FeeType": 0, "TX_Passthrough": 0,
            "TX_Description": "", "TX_Reference": "", "ChainTXID": "", "TX_ChainTXID": chain, **changes}


def toronet_line(*, address: str, asked: str = "3.01", toroforge_fee: str = "1.5468", chain: str = CHAIN,
                 **changes) -> dict:
    """The line in Toronet's history of the project wallet for that payment: the card charge less
    ToroForge's fee, into the project wallet."""
    value = card_charge(asked, toroforge_fee) - Decimal(toroforge_fee)
    return {"EV_Event": "ImportCurrencyWithCustomFee", "EV_Hash": chain, "EV_From": MINTER, "EV_To": address,
            "EV_Value": float(value), "EV_Value2": 0, "EV_Fee": 0, "EV_Commission": 0,
            "EV_Time": "2026-12-10T22:21:43.000Z", **changes}


def looked_up(*records) -> dict:
    """ToroForge's answer to looking a payment up: "result" false even when it found it."""
    return {"result": False, "status": 0, "data": list(records), "message": "fiat transactions have been queried"}
