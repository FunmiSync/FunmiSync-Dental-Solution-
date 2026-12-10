"""FumiSync's fee on a wallet top-up (owner, 2026-12-09).

The customer pays it on top of the amount; the wallet receives the amount. Every top-up is paid
into FumiSync's own project wallet (owner, 2026-12-10; billing.project_wallet), so ToroForge is
asked for the amount and the fee together, and the fee simply stays there: the customer's balance
grows by the amount alone. ToroForge adds its own fee at checkout, on top of both.

- Card: settings.funding_card_fee_rate of the amount (0.003, 0.3%: $3 on $1,000).
- Bank transfer: settings.funding_bank_fee_usd, one flat fee ($1). USD only: a flat fee in
  dollars means nothing for a naira wallet.

Both settings are 0, so no fee, until switched on.
"""
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.config import settings
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import PaymentTransaction
from app.schemas.api import toroforge_funding_fee_out
from app.services.billing.money import coerce_amount_decimal, currency_decimals, to_amount_minor
from app.services.billing_service import money_display_string

@dataclass(frozen=True)
class FundingFee:
    fee_minor: int  # what the customer pays us on top, in the currency's minor units


NO_FEE = FundingFee(fee_minor=0)


def funding_fee(*, payment_type: str, amount_minor: int, currency: str) -> FundingFee:
    """Our fee for a top-up of amount_minor. Raises ToroForgeValidationError for a bank top-up
    that is not more than its fee."""
    if amount_minor <= 0:
        raise ToroForgeValidationError("Amount must be finite, positive and within supported limits")
    if payment_type == "card":
        rate = settings.funding_card_fee_rate
        if not rate:
            return NO_FEE
        fee_minor = int((Decimal(amount_minor) * rate).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        return FundingFee(fee_minor=fee_minor)
    if payment_type == "bank":
        flat = settings.funding_bank_fee_usd
        if not flat or currency.strip().upper() != "USD":
            return NO_FEE
        fee_minor = int((flat * 10 ** currency_decimals("USD")).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        if amount_minor <= fee_minor:
            raise ToroForgeValidationError(f"A bank top-up must be more than its {flat:.2f} USD fee")
        return FundingFee(fee_minor=fee_minor)
    raise ToroForgeValidationError("Unsupported payment type")


def quote(*, amount: str, payment_type: str, currency: str) -> toroforge_funding_fee_out:
    """The fee for a top-up of `amount` (as typed) into a wallet of `currency`, before it starts.
    No total: ToroForge adds its own fee on its payment page, so the screen says that instead."""
    currency = currency.strip().upper()
    amount_minor = to_amount_minor(amount=coerce_amount_decimal(amount), currency=currency)
    fee_minor = funding_fee(payment_type=payment_type, amount_minor=amount_minor, currency=currency).fee_minor

    def shown(minor: int) -> str:
        return money_display_string(amount_minor=minor, currency=currency)
    return toroforge_funding_fee_out(
        payment_type=payment_type, currency=currency, amount_minor=amount_minor, fee_minor=fee_minor,
        amount_display=shown(amount_minor), fee_display=shown(fee_minor))


def amounts_toroforge_may_report(payment: PaymentTransaction) -> set[int]:
    """What a top-up's payment record may show paid in (TX_AmountToken, toroforge_records): the
    amount with our fee, as ToroForge is asked for since 2026-12-10, or the amount alone, for a
    top-up started before, when the fee was sent apart as a commission rate."""
    return {payment.amount_minor, payment.amount_minor + (payment.fee_minor or 0)}
