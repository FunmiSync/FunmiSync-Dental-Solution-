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
carries instead (cancel_by_link, owner 2026-12-12). When ToroForge cannot be asked, nothing says no
money was taken, so the top-up is not cancelled on that: it stays pending with the cancel noted on
it (CANCEL_ASKED), and the worker cancels it, and tells the payer, as soon as ToroForge says nobody
paid (review, 2026-12-17: it was cancelled at once, the payer told "no money was taken").

A link paid after it expired or was cancelled is still credited: such a top-up is asked about once
every LATE_CHECK_EVERY for LATE_FOR more, and added should the payment show up ("arrived late").
One whose ToroForge record shows a payment that cannot be added yet (not minted, its money not on
Toronet) is opened again, pending as its record says, so it is asked about for as long as it takes
(_kept_open; review, 2026-12-17: seen paid on its sixth day and dropped on the seventh, it stayed
"no money was taken" for good). And a top-up ToroForge once called paid (PAID_SEEN) is never again
closed as unpaid, whatever ToroForge answers later: that is for a person.

No database connection is held while ToroForge or Toronet is asked (review, 2026-12-17): what is
needed is read first and its transaction ended, and whatever is done with their answer starts a new
one that checks the top-up again under its row lock (_close, _kept_open, _add).

Each run asks first about the top-ups asked about least recently, those never asked before any
(review, 2026-12-16): oldest first, the few that stay unsettled for long (paid, their money not
on Toronet) were asked before a new one every time, and a run cut short never reached the new one.
Pending and late ones take turns the same way (review, 2026-12-16: the late ones came after every
pending one, so with many pending they could wait their whole week unasked). A late one's look is
noted before it is asked, whatever comes of it: its next is an hour on. The database picks them
(due): when each was last asked is a column (PaymentTransaction.checked_at), so a run reads the next
BATCH in turn, never every candidate (review, 2026-12-16).

Two runs at once ask about a top-up once (review, 2026-12-17). The wallets' job can be on two
worker processes at a time (one still working as the next sweep rings another), and both pick the
same top-ups. The first notes its look under the row lock and asks ToroForge; the second waited for
that lock, and asked ToroForge again: two questions for one answer, every top-up, while ToroForge
limits how many it takes. The run now carries when each top-up was last asked as it picked it, and
under the lock leaves one that has been asked about since (ASKED_MEANWHILE).
"""
import hmac
import logging
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import DateTime, and_, case, func, literal, or_, select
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
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
BATCH = 200  # top-ups one run looks at, at most: the database picks them in turn (due)

# The payment's and the ledger's failure reason; the wallet's activity says "Expired" or "Cancelled".
EXPIRED = "No payment reached ToroForge within an hour; no money was taken"
CANCELLED = "Cancelled on ToroForge's checkout page; no money was taken"
NOTICE = "top_up_expired"  # the bell's kind: a top-up closed with no money taken (expired, or cancelled)

# Noted in the payment's details, each with when:
PAID_SEEN = "toroforge_paid_at"    # ToroForge's record named its chain transaction: the card was charged
CANCEL_ASKED = "cancel_asked_at"   # the payer pressed cancel while ToroForge could not be asked
REOPENED_STAGE = "payment_shown_after_closing"  # closed unpaid, then opened again (_kept_open)

# What a check comes to (the sweep counts them).
ADDED, ARRIVED_LATE, EXPIRED_NOW, STILL_EXPIRED = "added", "arrived late", "expired", "still expired"
WAITING, NEEDS_PERSON, ERROR, SETTLED = "waiting", "needs a person", "error", "settled"
REOPENED = "reopened"  # closed unpaid, and ToroForge now shows a payment: pending again
NOT_REACHED = "not reached"  # its job ran out of time first: asked on the next run
ASKED_MEANWHILE = "asked by another run"  # picked by two runs at once: the other asked first
NOT_PICKED = object()  # a check made on its own, not from a run's pick: nothing to compare
# What cancelling comes to (the payer's page shows it): closed with no money taken (now, or
# before: cancelled, expired or failed), added (ToroForge has the payment), left pending
# (ToroForge may have it), or not confirmed (ToroForge could not be asked: pending until it can).
CANCELLED_NOW, STILL_PENDING, UNCONFIRMED = "cancelled", "pending", "unconfirmed"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _closed_unpaid(payment: PaymentTransaction) -> bool:
    """Expired, or cancelled by the payer: watched for a late payment."""
    return (payment.status == PaymentTransactionStatus.CANCELED
            and (payment.details or {}).get("stage") in (EXPIRED_STAGE, CANCELLED_STAGE))


def _paid_seen(payment: PaymentTransaction) -> bool:
    """ToroForge's record once named this top-up's chain transaction: never closed as unpaid."""
    return bool((payment.details or {}).get(PAID_SEEN))


def _cancel_asked(payment: PaymentTransaction) -> bool:
    """The payer pressed cancel while ToroForge could not be asked: cancelled once it says nobody paid."""
    return bool((payment.details or {}).get(CANCEL_ASKED))


def _moment(value: datetime | None) -> datetime | None:
    return None if value is None else as_utc(value)


async def _looked(db: AsyncSession, payment: PaymentTransaction, now: datetime, *, late: bool,
                  asked_at=NOT_PICKED) -> str | None:
    """A top-up is being asked about now: noted under its row lock, before it is asked. A pending
    one, so the payer's own check is never overwritten; one closed unpaid (late), so it goes behind
    the others whatever comes of asking (an error, a missing wallet), and its next look is an hour on.

    Returns why it is not asked about after all, or None. SETTLED: it was settled meanwhile.
    ASKED_MEANWHILE: asked_at is when it was last asked as the run picked it, and it has been asked
    about since: another run picked it too, and got to it first while this one waited for the lock."""
    payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == payment.id)
                              .with_for_update().execution_options(populate_existing=True))
    still_due = payment is not None and (
        _closed_unpaid(payment) if late else payment.status == PaymentTransactionStatus.PENDING)
    if not still_due:
        await db.commit()
        return SETTLED
    if asked_at is not NOT_PICKED and _moment(payment.checked_at) != _moment(asked_at):
        await db.commit()
        return ASKED_MEANWHILE
    payment.checked_at = now
    await db.commit()
    return None


def _last_asked():
    """When a top-up was last asked about: a pending one never asked, first of all; one closed
    unpaid and never asked since, when it was closed."""
    return case((PaymentTransaction.status == PaymentTransactionStatus.PENDING,
                 func.coalesce(PaymentTransaction.checked_at, literal(EPOCH, DateTime(timezone=True)))),
                else_=func.coalesce(PaymentTransaction.checked_at, PaymentTransaction.failed_at))


async def due(db: AsyncSession, *, now: datetime | None = None, limit: int = BATCH) -> list[UUID]:
    """Top-ups to ask ToroForge about now, the least recently asked first (never asked: first of
    all, oldest first), `limit` at most: pending ones whose checkout link came back, and ones closed
    unpaid (expired or cancelled) still watched for a late payment whose hourly look is due. A
    pending one whose payer pressed cancel has left the checkout: asked about without the wait."""
    return [payment_id for payment_id, _ in await _picked(db, now=now, limit=limit)]


async def _picked(db: AsyncSession, *, now: datetime | None = None,
                  limit: int = BATCH) -> list[tuple[UUID, datetime | None]]:
    """The top-ups that are due (due), each with when it was last asked as it was picked."""
    now = now or _now()
    pending = and_(PaymentTransaction.status == PaymentTransactionStatus.PENDING,
                   or_(PaymentTransaction.created_at <= now - FIRST_CHECK_AFTER,
                       PaymentTransaction.details[CANCEL_ASKED].as_string().is_not(None)))
    late = and_(PaymentTransaction.status == PaymentTransactionStatus.CANCELED,
                PaymentTransaction.failed_at >= now - LATE_FOR,
                PaymentTransaction.details["stage"].as_string().in_((EXPIRED_STAGE, CANCELLED_STAGE)),
                func.coalesce(PaymentTransaction.checked_at, PaymentTransaction.failed_at) <= now - LATE_CHECK_EVERY)
    rows = await db.execute(select(PaymentTransaction.id, PaymentTransaction.checked_at).where(
        PaymentTransaction.purpose == "wallet_funding", PaymentTransaction.external_payment_id.is_not(None),
        or_(pending, late)).order_by(_last_asked(), PaymentTransaction.created_at).limit(limit))
    return [(payment_id, asked_at) for payment_id, asked_at in rows]


async def any_due(db: AsyncSession) -> bool:
    """Whether the recovery sweep should ring the job that settles stuck actions."""
    return bool(await due(db, limit=1))


async def settle(db: AsyncSession, payments, *, now: datetime | None = None,
                 until: float | None = None) -> dict[str, int]:
    """Ask about every top-up that is due. One top-up's trouble never stops the others. until: the
    time.monotonic() after which no more are asked; those left are "not reached", and are the
    least recently asked, so the first on the next run (due). One another run asked about since
    this one picked it is left alone ("asked by another run")."""
    counts: dict[str, int] = {}
    for payment_id, asked_at in await _picked(db, now=now):
        if until is not None and time.monotonic() >= until:
            counts[NOT_REACHED] = counts.get(NOT_REACHED, 0) + 1
            continue
        try:
            outcome = await check(db, payment_id, payments, now=now, asked_at=asked_at)
        except Exception:
            await db.rollback()
            logger.exception("Could not settle a top-up", extra={"payment_transaction_id": str(payment_id)})
            outcome = ERROR
        if outcome != SETTLED:
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


async def check(db: AsyncSession, payment_id: UUID, payments, *, now: datetime | None = None,
                asked_at=NOT_PICKED) -> str:
    """Ask ToroForge about one top-up and act on the answer. payments: ToroForgePaymentClient.
    asked_at: when it was last asked as a run picked it (settle); asked about since, it is left."""
    now = now or _now()
    payment = await db.get(PaymentTransaction, payment_id, populate_existing=True)
    if payment is None or not payment.external_payment_id:
        return SETTLED
    late = _closed_unpaid(payment)
    if payment.status != PaymentTransactionStatus.PENDING and not late:
        return SETTLED  # the payer's own check, or another sweep, settled it meanwhile
    log_ctx = {"payment_transaction_id": str(payment.id), "external_payment_id": payment.external_payment_id}
    # Read before the look is noted: noting it commits, which ends the transaction, so no database
    # connection is held while ToroForge and Toronet are asked (review, 2026-12-17).
    wallet = await db.get(Wallet, payment.wallet_id) if payment.wallet_id else None
    left = await _looked(db, payment, now, late=late, asked_at=asked_at)
    if left is not None:
        return left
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

    if match is not None and not toroforge_records.unpaid(match):
        return await _payment_shown(db, service, payment, wallet, answer, match, late=late, now=now, log_ctx=log_ctx)
    if records and match is None:
        logger.error("ToroForge has a record for this top-up's id that does not match it (wallet, currency or "
                     "amount); a person must check it", extra=log_ctx)
        return NEEDS_PERSON
    if late:
        return STILL_EXPIRED
    if _paid_seen(payment):
        # ToroForge called it paid before, and shows no payment now (its API answering wrongly, or
        # a refund): never closed as "no money was taken" on that.
        logger.error("ToroForge said this top-up was paid, and now shows no payment for it; a person must check it",
                     extra=log_ctx)
        return NEEDS_PERSON
    if _cancel_asked(payment):
        return await _cancel_confirmed(db, service, payment_id, wallet, answer=answer, now=now, log_ctx=log_ctx)
    if now - as_utc(payment.created_at) < EXPIRE_AFTER:
        return WAITING
    return await _expire(db, service, payment_id, wallet, answer=answer, now=now)


async def _payment_shown(db: AsyncSession, service: ToroForgeFundingService, payment: PaymentTransaction,
                         wallet: Wallet, answer: dict, match: dict, *, late: bool, now: datetime, log_ctx: dict) -> str:
    """ToroForge's record shows a payment for this top-up (it does not say nobody paid): added once
    the record names its chain transaction and Toronet shows that transaction's money in the
    project wallet. Until then it is never expired, and never left closed (_kept_open)."""
    minted = toroforge_records.paid(match)  # the card was charged, and its money minted
    # Read now: a refused add rolls the session back, and a rolled-back row cannot be read.
    payment_id, started, to_note = payment.id, as_utc(payment.created_at), late or (minted and not _paid_seen(payment))
    line = await _money_arrived(service, payment, match, log_ctx) if minted else None
    if isinstance(line, dict):
        outcome = await _add(db, service, payment, wallet, answer, match, line, late=late, now=now, log_ctx=log_ctx)
        if outcome != WAITING:
            return outcome
    if to_note:
        kept = await _kept_open(db, service, payment_id, minted=minted, now=now, log_ctx=log_ctx)
        if kept is not None:
            return kept
    if isinstance(line, Exception):
        return ERROR
    if minted and line is None:
        # ToroForge says the card was charged: never expired. Its money not on Toronet an hour on
        # is for a person (the line may have fallen out of the history read, or never come).
        if now - started >= EXPIRE_AFTER:
            logger.error("ToroForge says this top-up was paid, but Toronet has not shown its money in the project "
                         "wallet for an hour; a person must check it", extra=log_ctx)
            return NEEDS_PERSON
        logger.info("ToroForge says this top-up was paid; its money is not on Toronet yet", extra=log_ctx)
    # Not minted yet, or the wallet could not take it now: never expired on a guess.
    return WAITING


async def _kept_open(db: AsyncSession, service: ToroForgeFundingService, payment_id: UUID, *, minted: bool,
                     now: datetime, log_ctx: dict) -> str | None:
    """ToroForge's record shows a payment that could not be added now (not minted, its money not on
    Toronet, Toronet not answering, or the wallet could not take it). Saved under the top-up's lock
    (review, 2026-12-17):

    - one closed unpaid is opened again (REOPENED): pending, as its record now says, so it is asked
      about on every run for as long as it takes, and no longer shown as "no money was taken".
      Before, it was asked about only until its week of late looks ended: one ToroForge called paid
      on the sixth day, its money not on Toronet yet, was dropped on the seventh for good;
    - once the record names its chain transaction (minted), that is noted for good (PAID_SEEN): the
      top-up is never again closed as unpaid, whatever ToroForge answers later (_close).

    None: it was pending and stays so. SETTLED: it was settled another way meanwhile."""
    payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == payment_id)
                              .with_for_update().execution_options(populate_existing=True))
    closed = payment is not None and _closed_unpaid(payment)
    if payment is None or not (closed or payment.status == PaymentTransactionStatus.PENDING):
        await db.commit()
        return SETTLED
    details = dict(payment.details or {})
    if minted:
        details.setdefault(PAID_SEEN, now.isoformat())
    if not closed:
        payment.details = details
        await db.commit()
        return None
    was = "was cancelled" if details.get("stage") == CANCELLED_STAGE else "expired"
    wallet = await db.get(Wallet, payment.wallet_id, populate_existing=True)
    ledger = await service.get_ledger_for_payment(payment.id, lock=True)
    payment.status, payment.failure_reason, payment.failed_at = PaymentTransactionStatus.PENDING, None, None
    payment.details = {**details, "stage": REOPENED_STAGE}
    payment.checked_at = now
    if ledger is not None and ledger.status == LedgerStatus.FAILED:
        ledger.status, ledger.failure_reason = LedgerStatus.PENDING, None
        ledger.details = {**(ledger.details or {}), "stage": REOPENED_STAGE}
    label = await wallet_label(db, wallet)
    record_event(db, by=FUMISYNC, action="funding_reopened", category="money",
                 summary=f"ToroForge shows a payment for the {money(payment.amount_minor, payment.currency)} top-up to "
                         f"{label} that {was}; it is pending again, and is added once its money reaches FumiSync",
                 target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))
    await db.commit()
    await invalidate_billing_scope(clinic_id=wallet.clinic_id, dso_id=wallet.dso_id)
    logger.warning("ToroForge shows a payment for a top-up closed unpaid; it is pending again", extra=log_ctx)
    return REOPENED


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
        payment.details = {**(payment.details or {}), "stage": "arrived_after_expiry"}
        payment.checked_at = now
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
    ledger row failed. None when it is no longer pending (settled another way meanwhile), or
    ToroForge once called it paid (PAID_SEEN): that one is never closed as unpaid. Not
    committed: the caller adds its log line first. answer: ToroForge's reply to the last look."""
    payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == payment_id)
                              .with_for_update().execution_options(populate_existing=True))
    if payment is None or payment.status != PaymentTransactionStatus.PENDING or _paid_seen(payment):
        return None
    ledger = await service.get_ledger_for_payment(payment.id, lock=True)
    payment.status = PaymentTransactionStatus.CANCELED
    payment.failure_reason = reason
    payment.failed_at = now
    payment.details = {**(payment.details or {}), "stage": stage,
                       "provider_response_encrypted": encrypt_json_secret(answer if isinstance(answer, dict) else {})}
    payment.checked_at = now  # watched for a late payment from here: its first look an hour on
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
    money not on Toronet yet, or a record that does not match: left pending, as the worker leaves
    it. No payment: cancelled, and still watched for a late payment, so money that turns up anyway
    is added (LATE_FOR).

    ToroForge not answering (down, or a reply without records while its API is): nothing says no
    money was taken, so the payer is not told so (review, 2026-12-17: it was cancelled at once with
    "no money was taken", and a payer who had paid could pay again). It stays pending with the
    cancel noted on it (CANCEL_ASKED), and the worker cancels it as soon as ToroForge says nobody
    paid, or adds it if somebody did (check).

    Only whoever started it may cancel it: the page that does it is in their browser. Returns
    CANCELLED_NOW, ADDED, STILL_PENDING or UNCONFIRMED; one closed or added before says so without
    asking."""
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
    paid_before = _paid_seen(payment)
    # The reading ends here, so no database connection is held while ToroForge and Toronet are
    # asked (review, 2026-12-17). What follows checks the top-up again under its lock (_close, _add).
    await db.commit()

    service = ToroForgeFundingService(db, payments)
    config = payments.client.config
    try:
        answer = await payments.get_payment_by_txid(admin=config.admin, adminpwd=config.adminpwd,
                                                    txid=payment.external_payment_id)
    except Exception as exc:
        logger.warning("Could not ask ToroForge about a top-up being cancelled (%s); it stays pending until "
                       "ToroForge can say whether it was paid", type(exc).__name__, extra=log_ctx)
        return await _note_cancel_asked(db, payment_id, now)
    if not toroforge_records.answered(answer):
        # Its message is not logged: ToroForge's messages repeat wallet addresses.
        logger.warning("ToroForge's answer about a top-up being cancelled had no records (keys: %s); it stays "
                       "pending until ToroForge can say whether it was paid",
                       sorted(answer) if isinstance(answer, dict) else type(answer).__name__, extra=log_ctx)
        return await _note_cancel_asked(db, payment_id, now)

    records = toroforge_records.records(answer)
    match = service.find_matching_fiat_transaction(records=records, payment=payment,
                                                   txid=payment.external_payment_id) if records else None
    if match is not None and toroforge_records.paid(match):
        line = await _money_arrived(service, payment, match, log_ctx)
        added = (await _add(db, service, payment, wallet, answer, match, line, late=False, now=now, log_ctx=log_ctx)
                 if isinstance(line, dict) else None)
        if added == ADDED:
            return ADDED
        if not paid_before:
            await _kept_open(db, service, payment_id, minted=True, now=now, log_ctx=log_ctx)
        return STILL_PENDING  # the card was charged; its money not on Toronet yet: never cancelled
    if match is not None and not toroforge_records.unpaid(match):
        return STILL_PENDING  # paid by its record, not minted yet: never cancelled
    if records and match is None:
        logger.error("ToroForge has a record for this top-up's id that does not match it (wallet, currency or "
                     "amount); a person must check it", extra=log_ctx)
        return STILL_PENDING
    if paid_before:
        logger.error("ToroForge said this top-up was paid, and now shows no payment for it; it is not cancelled: "
                     "a person must check it", extra=log_ctx)
        return STILL_PENDING

    payment = await _cancelled(db, service, payment_id, wallet, by=by, answer=answer, now=now)
    if payment is None:  # settled another way while ToroForge was asked
        return await cancel(db, payment_id, payments, wallet_id=wallet_id, by=by, now=now)
    await db.commit()
    await invalidate_billing_scope(clinic_id=wallet.clinic_id, dso_id=wallet.dso_id)
    logger.info("A top-up was cancelled on ToroForge's checkout page", extra=log_ctx)
    return CANCELLED_NOW


async def _cancelled(db: AsyncSession, service: ToroForgeFundingService, payment_id: UUID, wallet: Wallet, *,
                     by: Users | None, answer: dict, now: datetime) -> PaymentTransaction | None:
    """Close a top-up its payer cancelled, ToroForge having said nobody paid, with its line in the
    log as theirs. None when it is no longer pending. Not committed."""
    payment = await _close(db, service, payment_id, stage=CANCELLED_STAGE, reason=CANCELLED, answer=answer, now=now)
    if payment is None:
        return None
    label = await wallet_label(db, wallet)
    record_event(db, by=person(by) if by is not None else FUMISYNC, action="funding_cancelled", category="money",
                 status="failed",
                 summary=f"Cancelled adding {money(payment.amount_minor, payment.currency)} to {label} on "
                         f"ToroForge's checkout page. No money was taken.",
                 target=label, entity_type="payment", entity_id=payment.id, **money_log(wallet))
    return payment


async def _note_cancel_asked(db: AsyncSession, payment_id: UUID, now: datetime) -> str:
    """The payer pressed cancel, and ToroForge could not be asked: noted on the top-up under its
    lock, so the worker cancels it once ToroForge says nobody paid (check), without waiting for the
    hour. The first time stays: a second press changes nothing."""
    payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == payment_id)
                              .with_for_update().execution_options(populate_existing=True))
    if payment is not None and payment.status == PaymentTransactionStatus.PENDING and not _cancel_asked(payment):
        payment.details = {**(payment.details or {}), CANCEL_ASKED: now.isoformat()}
    await db.commit()
    return UNCONFIRMED


async def _cancel_confirmed(db: AsyncSession, service: ToroForgeFundingService, payment_id: UUID, wallet: Wallet, *,
                            answer: dict, now: datetime, log_ctx: dict) -> str:
    """The payer pressed cancel while ToroForge could not be asked (cancel), and ToroForge now says
    nobody paid: cancelled as they asked, whatever its age. Their page could only say it was still
    being checked, so the bell tells them it is closed and no money was taken."""
    opened = await db.get(PaymentTransaction, payment_id)
    payer = await db.get(Users, opened.started_by_user_id) if opened and opened.started_by_user_id else None
    payment = await _cancelled(db, service, payment_id, wallet, by=payer, answer=answer, now=now)
    if payment is None:
        return SETTLED
    await _tell_who_started_it(db, payment, wallet, await wallet_label(db, wallet), cancelled=True)
    await db.commit()
    await invalidate_billing_scope(clinic_id=wallet.clinic_id, dso_id=wallet.dso_id)
    logger.info("A top-up cancelled while ToroForge could not be asked is closed: ToroForge says nobody paid",
                extra=log_ctx)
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


async def _tell_who_started_it(db: AsyncSession, payment: PaymentTransaction, wallet: Wallet, label: str, *,
                               cancelled: bool = False) -> None:
    """The bell of whoever started a top-up now closed with no money taken: expired, or (cancelled)
    the cancel they asked for while ToroForge could not be asked, now confirmed."""
    payer = await db.get(Users, payment.started_by_user_id) if payment.started_by_user_id else None
    if payer is None or not payer.is_active:
        return
    # A stand-alone clinic's wallet, or the DSO's (as funding_receipts places its notices).
    clinic = await db.get(RegisteredClinics, wallet.clinic_id) if wallet.clinic_id else None
    if clinic is None and wallet.dso_id is None:
        return
    amount = funding_receipts.shown(payment.amount_minor, payment.currency)
    what = (f"your top-up of {amount} to {label} is cancelled, now that ToroForge has confirmed no payment was made."
            if cancelled else
            f"your top-up of {amount} to {label} expired, as no payment reached ToroForge within an hour.")
    db.add(UserNotification(
        id=uuid4(), user_id=payer.id, kind=NOTICE,
        # What matters most first: the bell shows two lines of a message.
        message=f"No money was taken: {what} You can start a new one.",
        clinic_id=clinic.id if clinic is not None else None,
        dso_id=wallet.dso_id if clinic is None else None))
