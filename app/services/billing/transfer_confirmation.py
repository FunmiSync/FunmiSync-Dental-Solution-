"""A treasury transfer ToroForge never answered: found out automatically (owner, 2026-12-09).

Nothing about it is guessed. ToroForge signs a transfer on its side, so without its answer we have
no transaction id; and it has no reference or idempotency key, so the transfer is never sent again.
The worker asks Toronet instead (reconciliation_checks.transfer_on_toronet), 1, 2, 5, 10, 20 and 30
minutes after it was sent, then every 30 minutes, until it knows:

- the treasury's history shows it (one line: the treasury to that clinic, that amount, since it was
  sent, an id no other transfer holds): posted with that TX_ID, both balances updated;
- no such line after an hour, and Toronet's balance shows the treasury still holds the money:
  closed as not sent, its amount no longer held; the DSO can send it again;
- anything else (two lines alike, a balance that does not add up): our team is alerted and the
  DSO told, once each. The worker keeps looking every 30 minutes; a person may settle it with
  tools.stuck_operations resolve <transfer id>.

When it is settled either way, the person who sent it and the DSO's owner get an email, and the
DSO's whole team a notice in the bell. A transfer closed as not sent is still watched for a day
(watch_late): should Toronet show it after all, it is posted, and the DSO and our team are told.
"""
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domain.operations import ReconciliationRequired
from app.infrastructure import line_queue
from app.models.entities import (
    Dso, ExternalOperation, RegisteredClinics, UserNotification, Users, Wallet, WalletTransfer, WalletTransferStatus,
)
from app.services import account_emails, sync_alerts
from app.services import reconciliation_service as reconciliation
from app.services.audit_logs import money
from app.services.billing.wallet_transfer_service import ToroForgeWalletTransferService
from app.services.clinic_notices import dso_team
from app.services.reconciliation_checks import HAPPENED, NOT_DONE, UNCLEAR, WAITING, Finding, as_utc

logger = logging.getLogger(__name__)

# How long after it was sent Toronet is asked; then every CHECK_EVERY.
CHECK_AT = tuple(timedelta(minutes=minutes) for minutes in (1, 2, 5, 10, 20, 30))
CHECK_EVERY = timedelta(minutes=30)
# "Not sent" is said an hour in at the earliest; a transfer is watched for a day after that.
WATCH_LATE_FOR = timedelta(hours=25)

# What a check comes to.
ARRIVED, NOT_SENT, ARRIVED_LATE = "arrived", "not_sent", "arrived_late"
CHECKING = "checking"            # the DSO's words when it needs a person
WAITING_STILL, NEEDS_PERSON, SETTLED = "waiting", "needs_person", "settled"

NOTICE = "transfer_update"                    # the bell's kind
UNCONFIRMED_ALERT = "transfer_unconfirmed"    # our team's alert: a person must settle it
ARRIVED_LATE_ALERT = "transfer_arrived_late"  # our team's alert: a "not sent" transfer arrived


def _now() -> datetime:
    return datetime.now(timezone.utc)


def next_check(created_at: datetime, now: datetime) -> datetime:
    sent = as_utc(created_at)
    for point in CHECK_AT:
        if now < sent + point:
            return sent + point
    return now + CHECK_EVERY


async def due(db: AsyncSession, *, now: datetime | None = None) -> list[UUID]:
    """Pending transfers whose check is due: booked and not run (Redis lost it), or never booked
    (the worker stopped before) once a minute old."""
    now = now or _now()
    return list((await db.scalars(select(WalletTransfer.id).where(
        WalletTransfer.status == WalletTransferStatus.PENDING,
        or_(WalletTransfer.next_check_at <= now,
            and_(WalletTransfer.next_check_at.is_(None), WalletTransfer.created_at <= now - CHECK_AT[0])),
    ).order_by(WalletTransfer.created_at))).all())


async def watched(db: AsyncSession, *, now: datetime | None = None) -> list[WalletTransfer]:
    """Transfers closed as not sent within the last day, still watched for a late arrival."""
    now = now or _now()
    return list((await db.scalars(select(WalletTransfer).where(
        WalletTransfer.status == WalletTransferStatus.FAILED,
        WalletTransfer.failure_reason == reconciliation.NOT_SENT_AT_TOROFORGE,
        WalletTransfer.created_at >= now - WATCH_LATE_FOR,
    ).order_by(WalletTransfer.created_at))).all())


async def check(db: AsyncSession, transfer_id: UUID, checks, *, now: datetime | None = None) -> str:
    """One look at Toronet for one transfer. Returns what came of it: arrived, not_sent, waiting,
    needs_person, or settled (by another look, or by a person, meanwhile)."""
    now = now or _now()
    transfer = await db.get(WalletTransfer, transfer_id, populate_existing=True)
    if transfer is None or transfer.status != WalletTransferStatus.PENDING:
        return SETTLED
    item = await reconciliation.transfer_item(db, transfer, now=now)
    if item.may_still_be_running:
        finding = Finding(WAITING, "ToroForge may still be answering")
    else:
        try:
            finding = await checks.check(item)
        except Exception as exc:  # ToroForge down: asked again at the next check
            await db.rollback()
            logger.warning("Could not ask Toronet about a transfer", extra={"wallet_transfer_id": str(transfer_id)},
                           exc_info=True)
            finding = Finding(WAITING, f"Could not ask Toronet ({type(exc).__name__})")

    if finding.outcome in (HAPPENED, NOT_DONE):
        happened = finding.outcome == HAPPENED
        try:
            await reconciliation.resolve(db, item.id, happened=happened, resolved_by=reconciliation.AUTOMATIC_CHECK,
                                         note=finding.evidence, fields=finding.fields)
        except Exception as exc:
            await db.rollback()
            transfer = await db.get(WalletTransfer, transfer_id, populate_existing=True)
            if transfer is None or transfer.status != WalletTransferStatus.PENDING:
                return SETTLED
            logger.exception("A transfer Toronet answered for could not be recorded",
                             extra={"wallet_transfer_id": str(transfer_id)})
            finding = Finding(UNCLEAR, f"{finding.evidence}; it could not be recorded ({type(exc).__name__})")
        else:
            state = ARRIVED if happened else NOT_SENT
            await _settled(db, transfer_id, state)
            return state
    return await _not_yet(db, transfer_id, finding, now=now)


async def settled_by_hand(db: AsyncSession, item_id: UUID) -> None:
    """A person recorded what Toronet shows (tools.stuck_operations resolve). For a treasury
    transfer, the DSO is told and our team's alert closed, as when the worker settles it."""
    transfer = await db.get(WalletTransfer, item_id, populate_existing=True)
    if transfer is None:
        operation = await db.get(ExternalOperation, item_id)
        if operation is None or operation.action != "wallet_transfer":
            return
        transfer = await db.get(WalletTransfer, reconciliation.transfer_id_in(operation.operation_key),
                                populate_existing=True)
    state = {WalletTransferStatus.COMPLETED: ARRIVED, WalletTransferStatus.FAILED: NOT_SENT}.get(
        transfer.status) if transfer else None
    if state is not None:
        await _settled(db, transfer.id, state)


async def watch_late(db: AsyncSession, checks, *, now: datetime | None = None) -> int:
    """Transfers closed as not sent within the last day: one Toronet shows after all is posted, and
    the DSO and our team are told. Returns how many arrived."""
    arrived = 0
    for transfer in await watched(db, now=now):
        transfer_id = transfer.id
        # Another transfer to the same clinic still being confirmed could be the line seen: wait
        # until it is settled and holds its own line.
        if await db.scalar(select(WalletTransfer.id).where(
                WalletTransfer.from_wallet_id == transfer.from_wallet_id,
                WalletTransfer.to_wallet_id == transfer.to_wallet_id,
                WalletTransfer.status == WalletTransferStatus.PENDING).limit(1)):
            continue
        try:
            finding = await checks.late_arrival(transfer)
        except Exception:
            await db.rollback()
            logger.warning("Could not ask Toronet about a transfer closed as not sent",
                           extra={"wallet_transfer_id": str(transfer_id)}, exc_info=True)
            continue
        if finding.outcome == UNCLEAR:
            await _alert_our_team(db, transfer_id, ARRIVED_LATE_ALERT, finding.evidence)
        if finding.outcome != HAPPENED:
            continue
        try:
            await ToroForgeWalletTransferService(db, transfer_client=None).post_late_arrival(
                transfer_id, finding.fields["TX_ID"], evidence=finding.evidence)
        except ReconciliationRequired as exc:
            await _alert_our_team(db, transfer_id, ARRIVED_LATE_ALERT, f"{finding.evidence}; not recorded: {exc}")
            continue
        await _settled(db, transfer_id, ARRIVED_LATE)
        await _alert_our_team(db, transfer_id, ARRIVED_LATE_ALERT,
                              f"{finding.evidence}. It had been closed as not sent; it is now posted.")
        arrived += 1
    return arrived


async def _not_yet(db: AsyncSession, transfer_id: UUID, finding: Finding, *, now: datetime) -> str:
    """Book the next look. Unclear: our team and the DSO are told, the first time only."""
    transfer = await db.scalar(select(WalletTransfer).where(WalletTransfer.id == transfer_id)
                               .with_for_update().execution_options(populate_existing=True))
    if transfer is None or transfer.status != WalletTransferStatus.PENDING:
        await db.rollback()
        return SETTLED
    if finding.outcome != UNCLEAR:
        transfer.next_check_at = next_check(transfer.created_at, now)
        await db.commit()
        return WAITING_STILL
    transfer.next_check_at = now + CHECK_EVERY
    first_time = transfer.person_told_at is None
    if first_time:
        transfer.person_told_at = now
        await _tell_dso(db, transfer, CHECKING)
    await db.commit()
    if first_time:
        await _alert_our_team(db, transfer_id, UNCONFIRMED_ALERT, finding.evidence)
        await line_queue.ring_account_emails()
    return NEEDS_PERSON


async def _settled(db: AsyncSession, transfer_id: UUID, state: str) -> None:
    """Tell the DSO what became of it; close our team's alert if there was one."""
    transfer = await db.get(WalletTransfer, transfer_id, populate_existing=True)
    await _tell_dso(db, transfer, state)
    await db.commit()
    await line_queue.ring_account_emails()
    if transfer.person_told_at is not None:
        clinic = await _receiving_clinic(db, transfer)
        if clinic is not None:
            await sync_alerts.resolve_codes(db, clinic, [UNCONFIRMED_ALERT])


async def _tell_dso(db: AsyncSession, transfer: WalletTransfer, state: str) -> None:
    """A notice in the bell for the DSO's whole team; an email to who sent it and to the DSO's
    owner. Added to the caller's transaction."""
    sender = await db.get(Wallet, transfer.from_wallet_id)
    clinic = await _receiving_clinic(db, transfer)
    if sender is None or sender.dso_id is None or clinic is None:
        return
    amount, name = money(transfer.amount_minor, transfer.currency), clinic.clinic_name
    words = {
        ARRIVED: f"Your transfer of {amount} to {name} arrived. ToroForge took longer than usual to confirm it.",
        NOT_SENT: (f"Your transfer of {amount} to {name} was not sent: ToroForge shows the money never left the "
                   "treasury. You can send it again."),
        CHECKING: (f"Your transfer of {amount} to {name} is still being confirmed with ToroForge, and our team is "
                   "checking it. Its amount stays set aside in the treasury until then."),
        ARRIVED_LATE: (f"Your transfer of {amount} to {name}, marked as not sent, arrived after all. If you sent it "
                       f"again, {name} received it twice: check its balance."),
    }[state]
    for user in await dso_team(db, sender.dso_id):
        db.add(UserNotification(id=uuid4(), user_id=user.id, kind=NOTICE, clinic_id=clinic.id, dso_id=sender.dso_id,
                                message=words))
    owner_id = await db.scalar(select(Dso.user_id).where(Dso.id == sender.dso_id))
    told = set()
    for user_id in (transfer.initiated_by_user_id, owner_id):
        user = await db.get(Users, user_id) if user_id else None
        if user is None or not user.is_active or not user.email or user.id in told:
            continue
        told.add(user.id)
        await account_emails.queue(db, to=user.email, kind="transfer_update", data={
            "name": user.full_name or user.email, "state": state, "amount": amount, "clinic": name,
            "detail": words, "link": settings.frontend_base_url})


async def _alert_our_team(db: AsyncSession, transfer_id: UUID, code: str, evidence: str) -> None:
    transfer = await db.get(WalletTransfer, transfer_id, populate_existing=True)
    clinic = await _receiving_clinic(db, transfer) if transfer else None
    if clinic is None:
        logger.error("A treasury transfer needs our team, and its clinic is gone",
                     extra={"wallet_transfer_id": str(transfer_id), "detail": evidence})
        return
    amount = money(transfer.amount_minor, transfer.currency)
    logger.error("A treasury transfer needs our team", extra={"wallet_transfer_id": str(transfer_id), "code": code})
    await sync_alerts.raise_alert(
        db, clinic, audience=sync_alerts.INTERNAL, code=code, subject=str(transfer_id),
        message=(f"The DSO's transfer of {amount} to {clinic.clinic_name}: {evidence}. Check the treasury on Toronet; "
                 f"settle it with tools.stuck_operations resolve {transfer_id}."))


async def _receiving_clinic(db: AsyncSession, transfer: WalletTransfer) -> RegisteredClinics | None:
    receiver = await db.get(Wallet, transfer.to_wallet_id)
    return await db.get(RegisteredClinics, receiver.clinic_id) if receiver and receiver.clinic_id else None
