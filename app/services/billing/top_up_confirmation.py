"""A top-up nobody finished paying: settled automatically (owner, 2026-12-10).

When someone presses Add money, ToroForge sends back its transaction id with a checkout link
(toroforge_records: a start without an id is failed at once), and the top-up waits as pending. It
used to be settled only when the payer came back from the checkout, or pressed "Check payment"
on the wallet page. A payer who never did (ToroForge's card service was down for maintenance, the
tab was closed) left it pending for good.

Now the worker's sweep asks ToroForge about each one, every few minutes, from FIRST_CHECK_AFTER
(the payer may still be on the checkout page before that) (workers.stuck_actions):

- ToroForge's record names the chain transaction that minted it (toroforge_records.paid) and
  Toronet shows that transaction's money in FumiSync's project wallet (toroforge_records.arrival):
  added to the wallet's balance, the same way the payer's own check adds it
  (funding_service.record_verified_funding_success), receipt and notices included;
- paid by its record, but not minted yet, or its money not on Toronet yet: asked again, never
  expired; an hour on with the money still not on Toronet, our team is told in the log;
- not paid (no record, or the record says so) EXPIRE_AFTER after it started (an hour, the owner's
  choice): closed as expired, no money taken, and whoever started it gets a notice in the bell
  (`top_up_expired`). Nobody else was waiting for it, so nobody else is told;
- ToroForge or Toronet not answering: asked again on the next sweep, never expired;
- a record for this id that does not match the top-up (another wallet or amount): left pending
  for a person, with an error in the log.

The payer can also close it at once: ToroForge's checkout page has a cancel button, which brings
them back to FumiSync's "Payment cancelled" page, and that page cancels it (cancel, owner
2026-12-10). FumiSync asks ToroForge first: a payment already there is added, never cancelled.
That page opens in a new tab, which may not be logged in, so it cancels with the key its link
carries instead (cancel_by_link, owner 2026-12-12).

A link paid after it expired or was cancelled is still credited: such a top-up is asked about once
every LATE_CHECK_EVERY for LATE_FOR more, and added should the payment show up ("arrived late").

Each sweep asks first about the pending top-ups asked about least recently, those never asked before
any (review, 2026-12-16): oldest first, the few that stay unsettled for long (paid, their money not
on Toronet) were asked before a new one every time, and a sweep cut short never reached the new one.
"""
import hmac
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.cache.toroforge_billing_cache import invalidate_billing_scope
from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.models.entities import (
    LedgerStatus, PaymentTransaction, PaymentTransactionStatus, RegisteredClinics, UserNotification, Users, Wallet,
)
from app.security.encryption import encrypt_json_secret
from app.services.audit_logs import FUMISYNC, money, money_log, person, record_event, wallet_label
from app.services.billing import funding_receipts, toroforge_records
from app.services.billing.funding_service import ToroForgeFundingService, cancel_key
from app.services.billing_service import CANCELLED_STAGE, EXPIRED_STAGE
from app.services.errors import NotFound, PermissionDenied
from app.services.reconciliation_checks import as_utc

logger = logging.getLogger(__name__)

FIRST_CHECK_AFTER = timedelta(minutes=10)
EXPIRE_AFTER = timedelta(hours=1)  # the owner's choice, 2026-12-10
LATE_FOR = timedelta(days=7)
LATE_CHECK_EVERY = timedelta(hours=1)
EPOCH = datetime.min.replace(tzinfo=timezone.utc)

# The payment's and the ledger's failure reason; the wallet's activity says "Expired" or "Cancelled".
EXPIRED = "No payment reached ToroForge within an hour; no money was taken"
CANCELLED = "Cancelled on ToroForge's checkout page; no money was taken"
NOTICE = "top_up_expired"  # the bell's kind

# What a check comes to (the sweep counts them).
ADDED, ARRIVED_LATE, EXPIRED_NOW, STILL_EXPIRED = "added", "arrived late", "expired", "still expired"
WAITING, NEEDS_PERSON, ERROR, SETTLED = "waiting", "needs a person", "error", "settled"
# What cancelling comes to (the payer's page shows it): closed with no money taken (now, or
# before: cancelled, expired or failed), added (ToroForge has the payment), or left pending.
CANCELLED_NOW, STILL_PENDING = "cancelled", "pending"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _closed_unpaid(payment: PaymentTransaction) -> bool:
    """Expired, or cancelled by the payer: watched for a late payment."""
    return (payment.status == PaymentTransactionStatus.CANCELED
            and (payment.details or {}).get("stage") in (EXPIRED_STAGE, CANCELLED_STAGE))


def _last_looked(payment: PaymentTransaction) -> datetime:
    """When the sweep last asked about a pending top-up (EPOCH: never)."""
    looked = (payment.details or {}).get("looked_at")
    try:
        return as_utc(datetime.fromisoformat(looked)) if looked else EPOCH
    except (TypeError, ValueError):
        return EPOCH


async def _looked(db: AsyncSession, payment: PaymentTransaction, now: datetime) -> bool:
    """A pending top-up is being asked about now: noted under its lock, so the payer's own check is
    never overwritten. False: it was settled meanwhile."""
    payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == payment.id)
                              .with_for_update().execution_options(populate_existing=True))
    if payment is None or payment.status != PaymentTransactionStatus.PENDING:
        await db.commit()
        return False
    payment.details = {**(payment.details or {}), "looked_at": now.isoformat()}
    await db.commit()
    return True


def _last_asked(payment: PaymentTransaction) -> datetime:
    asked = (payment.details or {}).get("checked_at")
    try:
        return as_utc(datetime.fromisoformat(asked)) if asked else as_utc(payment.failed_at)
    except (TypeError, ValueError):
        return as_utc(payment.failed_at)


async def due(db: AsyncSession, *, now: datetime | None = None) -> list[UUID]:
    """Top-ups to ask ToroForge about now: pending ones whose checkout link came back, least
    recently asked first, and ones closed unpaid (expired or cancelled) still watched for a late
    payment whose hourly look is due."""
    now = now or _now()
    pending = list((await db.scalars(select(PaymentTransaction).where(
        PaymentTransaction.purpose == "wallet_funding",
        PaymentTransaction.status == PaymentTransactionStatus.PENDING,
        PaymentTransaction.external_payment_id.is_not(None),
        PaymentTransaction.created_at <= now - FIRST_CHECK_AFTER,
    ).order_by(PaymentTransaction.created_at))).all())
    pending.sort(key=_last_looked)  # stable: those never asked stay oldest first
    watched = (await db.scalars(select(PaymentTransaction).where(
        PaymentTransaction.purpose == "wallet_funding",
        PaymentTransaction.status == PaymentTransactionStatus.CANCELED,
        PaymentTransaction.external_payment_id.is_not(None),
        PaymentTransaction.failed_at >= now - LATE_FOR,
    ).order_by(PaymentTransaction.created_at))).all()
    late = [payment.id for payment in watched
            if _closed_unpaid(payment) and _last_asked(payment) <= now - LATE_CHECK_EVERY]
    return [*(payment.id for payment in pending), *late]


async def any_due(db: AsyncSession) -> bool:
    """Whether the recovery sweep should ring the job that settles stuck actions."""
    return bool(await due(db))


async def settle(db: AsyncSession, payments, *, now: datetime | None = None) -> dict[str, int]:
    """Ask about every top-up that is due. One top-up's trouble never stops the others."""
    counts: dict[str, int] = {}
    for payment_id in await due(db, now=now):
        try:
            outcome = await check(db, payment_id, payments, now=now)
        except Exception:
            await db.rollback()
            logger.exception("Could not settle a top-up", extra={"payment_transaction_id": str(payment_id)})
            outcome = ERROR
        if outcome != SETTLED:
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


async def check(db: AsyncSession, payment_id: UUID, payments, *, now: datetime | None = None) -> str:
    """Ask ToroForge about one top-up and act on the answer. payments: ToroForgePaymentClient."""
    now = now or _now()
    payment = await db.get(PaymentTransaction, payment_id, populate_existing=True)
    if payment is None or not payment.external_payment_id:
        return SETTLED
    late = _closed_unpaid(payment)
    if payment.status != PaymentTransactionStatus.PENDING and not late:
        return SETTLED  # the payer's own check, or another sweep, settled it meanwhile
    if not late and not await _looked(db, payment, now):
        return SETTLED
    log_ctx = {"payment_transaction_id": str(payment.id), "external_payment_id": payment.external_payment_id}
    wallet = await db.get(Wallet, payment.wallet_id) if payment.wallet_id else None
    if wallet is None:
        logger.error("A top-up's wallet is missing; a person must check it", extra=log_ctx)
        return NEEDS_PERSON

    config = payments.client.config
    try:
        answer = await payments.get_payment_by_txid(admin=config.admin, adminpwd=config.adminpwd,
                                                    txid=payment.external_payment_id)
    except Exception as exc:
        logger.warning("Could not ask ToroForge about a top-up (%s); asked again on the next sweep",
                       type(exc).__name__, extra=log_ctx)
        return ERROR

    if not toroforge_records.answered(answer):
        # No records list at all (an error while ToroForge's API is down): it is not an answer, so
        # the top-up is never expired on it. Its message is not logged: ToroForge's messages
        # repeat wallet addresses.
        logger.warning("ToroForge's answer about a top-up had no records (keys: %s); asked again on the next "
                       "sweep", sorted(answer) if isinstance(answer, dict) else type(answer).__name__, extra=log_ctx)
        return ERROR

    # ToroForge answers "result": false whatever it found, so its records decide
    # (toroforge_records). No record, or ours saying nobody paid, is no payment yet.
    records = toroforge_records.records(answer)
    service = ToroForgeFundingService(db, payments)
    match = service.find_matching_fiat_transaction(records=records, payment=payment,
                                                   txid=payment.external_payment_id) if records else None

    if match is not None and toroforge_records.paid(match):
        line = await _money_arrived(service, payment, match, log_ctx)
        if isinstance(line, dict):
            return await _add(db, service, payment, wallet, answer, match, line, late=late, now=now, log_ctx=log_ctx)
        await _asked(db, payment, now, late=late)
        if isinstance(line, Exception):
            return ERROR
        # ToroForge says the card was charged: never expired. Its money not on Toronet an hour on
        # is for a person (the line may have fallen out of the history read, or never come).
        if not late and now - as_utc(payment.created_at) >= EXPIRE_AFTER:
            logger.error("ToroForge says this top-up was paid, but Toronet has not shown its money in the project "
                         "wallet for an hour; a person must check it", extra=log_ctx)
            return NEEDS_PERSON
        logger.info("ToroForge says this top-up was paid; its money is not on Toronet yet", extra=log_ctx)
        return WAITING
    if match is not None and not toroforge_records.unpaid(match):
        # Paid by its record, but not minted into the project wallet yet: never expired on a guess.
        await _asked(db, payment, now, late=late)
        return WAITING
    if records and match is None:
        logger.error("ToroForge has a record for this top-up's id that does not match it (wallet, currency or "
                     "amount); a person must check it", extra=log_ctx)
        await _asked(db, payment, now, late=late)
        return NEEDS_PERSON
    if late:
        await _asked(db, payment, now, late=True)
        return STILL_EXPIRED
    if now - as_utc(payment.created_at) < EXPIRE_AFTER:
        return WAITING
    return await _expire(db, service, payment_id, wallet, answer=answer, now=now)


async def _asked(db: AsyncSession, payment: PaymentTransaction, now: datetime, *, late: bool) -> None:
    """A top-up closed unpaid was asked about: its next look is an hour from now."""
    if late:
        payment.details = {**(payment.details or {}), "checked_at": now.isoformat()}
        await db.commit()


async def _money_arrived(service: ToroForgeFundingService, payment: PaymentTransaction, match: dict,
                        log_ctx: dict) -> dict | None | Exception:
    """Toronet's line for a payment ToroForge calls paid (toroforge_records.arrival); None while its
    money is not in the project wallet; the error when Toronet did not answer."""
    try:
        return await service.money_arrived(payment, match)
    except Exception as exc:
        # Only the kind: Toronet's messages repeat the address.
        logger.warning("Could not ask Toronet about a paid top-up (%s); asked again on the next sweep",
                       type(exc).__name__, extra=log_ctx)
        return exc


async def _add(db: AsyncSession, service: ToroForgeFundingService, payment: PaymentTransaction, wallet: Wallet,
               answer: dict, match: dict, line: dict, *, late: bool, now: datetime, log_ctx: dict) -> str:
    """ToroForge has the payment, and Toronet shows its money in the project wallet (line): add it
    to the wallet's balance."""
    if late:
        # Paid after it was closed (expired, or cancelled by the payer): open it again, so it is
        # added the normal way, with its receipt and notices. Saved together with the money, or not at all.
        payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == payment.id)
                                  .with_for_update().execution_options(populate_existing=True))
        if not _closed_unpaid(payment):
            return SETTLED
        closed = "was cancelled" if (payment.details or {}).get("stage") == CANCELLED_STAGE else "expired"
        ledger = await service.get_ledger_for_payment(payment.id, lock=True)
        payment.status, payment.failure_reason, payment.failed_at = PaymentTransactionStatus.PENDING, None, None
        payment.details = {**(payment.details or {}), "stage": "arrived_after_expiry", "checked_at": now.isoformat()}
        if ledger is not None:
            ledger.status, ledger.failure_reason = LedgerStatus.PENDING, None
            ledger.details = {**(ledger.details or {}), "stage": "arrived_after_expiry"}
        label = await wallet_label(db, wallet)
        record_event(db, by=FUMISYNC, action="funding_arrived_late", category="money",
                     summary=f"{money(payment.amount_minor, payment.currency)} for {label} arrived after it {closed}; "
                             f"it is added now",
                     target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))
        await db.flush()

    try:
        await service.record_verified_funding_success(
            payment_transaction_id=payment.id,
            provider_response={**answer, "matched_record": match, "toronet_line": line}, by=FUMISYNC)
    except ToroForgeValidationError:
        # The service refused it (the balance would pass its limit, say) and rolled everything
        # back, a reopened closed top-up included; the next sweep asks again.
        logger.info("ToroForge has the payment, but it is not added yet; asked again on the next sweep", extra=log_ctx)
        return WAITING
    return ARRIVED_LATE if late else ADDED


async def _close(db: AsyncSession, service: ToroForgeFundingService, payment_id: UUID, *, stage: str,
                 reason: str, answer: dict, now: datetime) -> PaymentTransaction | None:
    """Close a pending top-up with no money taken, under its row lock: the payment canceled, its
    ledger row failed. None when it is no longer pending (settled another way meanwhile). Not
    committed: the caller adds its log line first. answer: ToroForge's reply to the last look."""
    payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == payment_id)
                              .with_for_update().execution_options(populate_existing=True))
    if payment is None or payment.status != PaymentTransactionStatus.PENDING:
        return None
    ledger = await service.get_ledger_for_payment(payment.id, lock=True)
    payment.status = PaymentTransactionStatus.CANCELED
    payment.failure_reason = reason
    payment.failed_at = now
    payment.details = {**(payment.details or {}), "stage": stage, "checked_at": now.isoformat(),
                       "provider_response_encrypted": encrypt_json_secret(answer if isinstance(answer, dict) else {})}
    if ledger is not None and ledger.status == LedgerStatus.PENDING:
        ledger.status = LedgerStatus.FAILED
        ledger.failure_reason = reason
        ledger.details = {**(ledger.details or {}), "stage": stage}
    return payment


async def _expire(db: AsyncSession, service: ToroForgeFundingService, payment_id: UUID, wallet: Wallet, *,
                  answer: dict, now: datetime) -> str:
    """No payment after EXPIRE_AFTER: closed, no money taken, and whoever started it is told."""
    payment = await _close(db, service, payment_id, stage=EXPIRED_STAGE, reason=EXPIRED, answer=answer, now=now)
    if payment is None:
        return SETTLED
    label = await wallet_label(db, wallet)
    record_event(db, by=FUMISYNC, action="funding_expired", category="money", status="failed",
                 summary=f"Adding {money(payment.amount_minor, payment.currency)} to {label} expired: no payment "
                         f"reached ToroForge within an hour. No money was taken.",
                 target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))
    await _tell_who_started_it(db, payment, wallet, label)
    await db.commit()
    await invalidate_billing_scope(clinic_id=wallet.clinic_id, dso_id=wallet.dso_id)
    logger.info("A top-up nobody paid expired", extra={"payment_transaction_id": str(payment.id)})
    return EXPIRED_NOW


async def cancel(db: AsyncSession, payment_id: UUID, payments, *, wallet_id: UUID, by: Users,
                 now: datetime | None = None) -> str:
    """The payer pressed cancel on ToroForge's checkout page (owner, 2026-12-10): close the top-up
    now instead of after the hour. payments: ToroForgePaymentClient.

    ToroForge is asked first. Paid already (in another tab, before cancel was pressed in an old
    one): it is added once Toronet shows its money, never cancelled. Paid but not minted yet, its
    money not on Toronet yet, or a record that does not match: left pending, as the worker leaves it. No payment, or no answer: cancelled, and still
    watched for a late payment, so money that turns up anyway is added (LATE_FOR).

    Only whoever started it may cancel it: the page that does it is in their browser. Returns
    CANCELLED_NOW, ADDED or STILL_PENDING; one closed or added before says so without asking."""
    now = now or _now()
    payment = await db.scalar(select(PaymentTransaction).where(
        PaymentTransaction.id == payment_id, PaymentTransaction.wallet_id == wallet_id,
        PaymentTransaction.purpose == "wallet_funding").execution_options(populate_existing=True))
    if payment is None:
        raise NotFound("Top-up not found")
    if payment.started_by_user_id != by.id:
        raise PermissionDenied("Only the person who started this top-up can cancel it")
    if payment.status == PaymentTransactionStatus.SUCCEEDED:
        return ADDED
    if payment.status != PaymentTransactionStatus.PENDING:
        return CANCELLED_NOW  # cancelled, expired or failed before: no money was taken
    log_ctx = {"payment_transaction_id": str(payment.id), "external_payment_id": payment.external_payment_id}
    if not payment.external_payment_id:
        # Only an API restart mid-start leaves one: the stuck check closes it (nobody got its link).
        return STILL_PENDING
    wallet = await db.get(Wallet, payment.wallet_id)

    service = ToroForgeFundingService(db, payments)
    config = payments.client.config
    try:
        answer = await payments.get_payment_by_txid(admin=config.admin, adminpwd=config.adminpwd,
                                                    txid=payment.external_payment_id)
    except Exception as exc:
        logger.warning("Could not ask ToroForge about a top-up being cancelled (%s); cancelled, and still "
                       "watched for a late payment", type(exc).__name__, extra=log_ctx)
        answer = {}
    else:
        records = toroforge_records.records(answer)
        match = service.find_matching_fiat_transaction(records=records, payment=payment,
                                                       txid=payment.external_payment_id) if records else None
        if match is not None and toroforge_records.paid(match):
            line = await _money_arrived(service, payment, match, log_ctx)
            if not isinstance(line, dict):
                return STILL_PENDING  # the card was charged; its money not on Toronet yet: never cancelled
            added = await _add(db, service, payment, wallet, answer, match, line, late=False, now=now,
                               log_ctx=log_ctx)
            return ADDED if added == ADDED else STILL_PENDING
        if match is not None and not toroforge_records.unpaid(match):
            return STILL_PENDING  # paid by its record, not minted yet: never cancelled
        if records and match is None:
            logger.error("ToroForge has a record for this top-up's id that does not match it (wallet, currency or "
                         "amount); a person must check it", extra=log_ctx)
            return STILL_PENDING

    payment = await _close(db, service, payment_id, stage=CANCELLED_STAGE, reason=CANCELLED, answer=answer, now=now)
    if payment is None:  # settled another way while ToroForge was asked
        return await cancel(db, payment_id, payments, wallet_id=wallet_id, by=by, now=now)
    label = await wallet_label(db, wallet)
    record_event(db, by=person(by), action="funding_cancelled", category="money", status="failed",
                 summary=f"Cancelled adding {money(payment.amount_minor, payment.currency)} to {label} on "
                         f"ToroForge's checkout page. No money was taken.",
                 target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))
    await db.commit()
    await invalidate_billing_scope(clinic_id=wallet.clinic_id, dso_id=wallet.dso_id)
    logger.info("A top-up was cancelled on ToroForge's checkout page", extra=log_ctx)
    return CANCELLED_NOW


async def cancel_by_link(db: AsyncSession, payment_id: UUID, key: str, payments, *,
                         now: datetime | None = None) -> str:
    """The cancel page, with the key its link carries (owner, 2026-12-12). ToroForge brings the payer
    back to it in a new tab, and that tab may not be logged in (an old tab still holding the login, a
    browser that blocks the API's cookies): before, the page then cancelled nothing, and the wallet
    showed the top-up pending for the rest of the hour.

    The key (funding_service.cancel_key) proves the link is the one FumiSync gave ToroForge for this
    top-up, which only its payer's checkout page holds: cancelled as if they had asked, by the same
    rules (cancel), and logged as theirs. A wrong key and an unknown top-up get the same NotFound,
    and ToroForge is not asked about either."""
    payment = await db.scalar(select(PaymentTransaction).where(
        PaymentTransaction.id == payment_id, PaymentTransaction.purpose == "wallet_funding"))
    # As bytes: compare_digest refuses text that is not plain ASCII (a TypeError, so a 500).
    if payment is None or not hmac.compare_digest(key.encode(), cancel_key(payment.id).encode()):
        raise NotFound("Top-up not found")
    payer = await db.get(Users, payment.started_by_user_id) if payment.started_by_user_id else None
    if payer is None:
        raise NotFound("Top-up not found")
    return await cancel(db, payment.id, payments, wallet_id=payment.wallet_id, by=payer, now=now)


async def _tell_who_started_it(db: AsyncSession, payment: PaymentTransaction, wallet: Wallet, label: str) -> None:
    payer = await db.get(Users, payment.started_by_user_id) if payment.started_by_user_id else None
    if payer is None or not payer.is_active:
        return
    # A stand-alone clinic's wallet, or the DSO's (as funding_receipts places its notices).
    clinic = await db.get(RegisteredClinics, wallet.clinic_id) if wallet.clinic_id else None
    if clinic is None and wallet.dso_id is None:
        return
    amount = funding_receipts.shown(payment.amount_minor, payment.currency)
    db.add(UserNotification(
        id=uuid4(), user_id=payer.id, kind=NOTICE,
        # What matters most first: the bell shows two lines of a message.
        message=(f"No money was taken: your top-up of {amount} to {label} expired, as no payment reached "
                 f"ToroForge within an hour. You can start a new one."),
        clinic_id=clinic.id if clinic is not None else None,
        dso_id=wallet.dso_id if clinic is None else None))
