"""Find and resolve outside actions whose outcome is unknown.

When a dental system or a CRM does not answer, ExternalOperations parks the action as
"uncertain" (or leaves it "in_flight" if the process died mid-call) and refuses to
repeat it, so a retry can never book twice. Funding starts whose checkout link never came back
are parked the same way, as pending payments with no provider id. Wallets and transfers are never
here: they are FumiSync's own ledger, with no outside call (owner, 2026-12-10).

It is settled automatically (owner, 2026-12-09: no command to run): the worker's jobs run
auto_resolve() every few minutes from read-only provider checks (reconciliation_checks). Each
action is asked again on its own schedule (ASK_AGAIN_AFTER), the least recently asked first, so
those that need a person never hold newer ones up (review, 2026-12-16). What stays unclear is left
for a person, who checks the provider and records here what really happened:
- happened:  the stored result is reused, so nothing is sent again;
- not done:  the action is closed as failed, and a fresh attempt is allowed.
Every resolution is written to the audit log with who checked and why.
"""
import logging
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import DateTime, func, literal, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.ids import exact_id
from app.models.entities import (
    ExternalOperation, LedgerDirection, LedgerEntryType, Patients, PaymentTransaction, PaymentTransactionStatus,
    WalletLedgerEntry,
)
from app.security.encryption import encrypt_json_secret
from app.services.audit_logs import FUMISYNC, Actor, record_audit, support
from app.services.billing.funding_service import ToroForgeFundingService
from app.services.billing_service import money_amount_string
from app.services.errors import Conflict, InvalidRequest, NotFound, ServiceError
from app.services.external_operations import ExternalOperations
from app.services.reconciliation_checks import HAPPENED, UNCLEAR, WAITING, Finding

logger = logging.getLogger(__name__)

UNKNOWN_STATES = ("in_flight", "uncertain")
# A call younger than this may still be running; resolving it could race the real reply.
STILL_RUNNING = timedelta(minutes=10)
# Which stuck actions a job settles (workers.stuck_actions): the dental systems' and CRMs', apart
# from the wallets' (ToroForge's), so neither provider's slowness holds the other up.
OPERATIONS, FUNDING = ("operation",), ("funding_start",)
# When the automatic check asks again about a stuck action it could not settle, by what came of
# asking: one still waiting at the next run, one whose provider failed a little later, and one that
# needs a person hourly, in case its provider has since made it clear (review, 2026-12-16: those
# needing a person were asked first on every run, and a job out of time never reached the newer
# ones behind them). A person can resolve it any time (resolve).
ASK_AGAIN_AFTER = {"waiting": timedelta(minutes=5), "error": timedelta(minutes=15),
                   "needs a person": timedelta(hours=1)}
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
BATCH = 200  # stuck actions of one kind a run looks at, at most: the database picks them in turn

# What the operator reads off the provider when the action did happen. The workflow
# reuses the stored result instead of calling the provider a second time.
SUCCESS_FIELDS: dict[str, tuple[str, ...]] = {
    "patient_create": ("PatNum",),
    "appointment_create": ("AptNum",),
    "crm_contact_create": ("contact_ref",),
    "crm_appointment_create": ("appointment_ref",),
    "commslog": (),
    "popup": (),
    "funding_start": ("TX_ID",),
}
INTEGER_FIELDS = {"PatNum", "AptNum"}

WHERE_TO_CHECK = {
    "patient_create": "OpenDental: was the patient created? Note the PatNum.",
    "appointment_create": "OpenDental: was the appointment created? Note the AptNum.",
    "crm_contact_create": "The clinic's CRM: was the patient added as a contact? Note the contact's id.",
    "crm_appointment_create": ("The clinic's CRM: was the appointment booked for this contact? Staff may have moved "
                               "it since. Note the appointment's id."),
    "commslog": "OpenDental: was the comm log added to the patient?",
    "popup": "OpenDental: was the popup added to the patient?",
    "funding_start": "ToroForge: does a payment exist for this wallet and amount? Usually not; the payer never got a link.",
}


@dataclass
class StuckItem:
    kind: str                      # "operation" or "funding_start"
    id: UUID
    action: str
    state: str
    age: timedelta
    may_still_be_running: bool
    context: dict[str, str] = field(default_factory=dict)
    checked_at: datetime | None = None     # when the automatic check last asked; None: never
    next_check_at: datetime | None = None  # not asked again before; None: at the next run

    @property
    def where_to_check(self) -> str:
        return WHERE_TO_CHECK.get(self.action, "Check the provider for this action.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age(created_at: datetime, now: datetime) -> timedelta:
    return now - _utc(created_at)


def _utc(when: datetime | None) -> datetime | None:
    if when is not None and when.tzinfo is None:  # SQLite drops tzinfo; PostgreSQL keeps it
        when = when.replace(tzinfo=timezone.utc)
    return when


# ------------------------------------------------------------------ list

async def list_unknown_outcomes(db: AsyncSession, *, now: datetime | None = None) -> list[StuckItem]:
    """Every stuck action, oldest first, with what a person needs to check it (tools.stuck_operations
    list). The clinics of stuck patients are read in one query, not one each."""
    now = now or _now()
    operations = (await db.scalars(select(ExternalOperation).where(ExternalOperation.state.in_(UNKNOWN_STATES))
                                   .order_by(ExternalOperation.created_at))).all()
    patients = [operation.resource_id for operation in operations if operation.action == "patient_create"]
    clinics = dict((await db.execute(select(Patients.id, Patients.clinic_id).where(Patients.id.in_(patients)))).all()) \
        if patients else {}
    items = [_operation_item(operation, now, context=_operation_context(operation, clinics)) for operation in operations]
    payments = (await db.scalars(select(PaymentTransaction).where(*_funding_starts())
                                 .order_by(PaymentTransaction.created_at))).all()
    items += [_funding_item(payment, now, context=_funding_context(payment)) for payment in payments]
    return items


async def due_outcomes(db: AsyncSession, *, kinds=OPERATIONS + FUNDING, now: datetime | None = None,
                       limit: int = BATCH) -> list[StuckItem]:
    """The stuck actions of these kinds the automatic check should ask about now: those whose next
    check has come, the least recently asked first (never asked: first of all, oldest first), `limit`
    of each kind at most. The database filters and orders them (review, 2026-12-16: every stuck
    action was read, with a query each for its clinic, and then filtered). One that may still be
    running (STILL_RUNNING) is not due yet: never asked, it would go first, and a run's batch full
    of them was skipped whole while the older ones behind waited (review, 2026-12-16)."""
    now = now or _now()
    items: list[StuckItem] = []
    if "operation" in kinds:
        operations = await db.scalars(select(ExternalOperation).where(
            ExternalOperation.state.in_(UNKNOWN_STATES), *_due(ExternalOperation, now))
            .order_by(_last_checked(ExternalOperation), ExternalOperation.created_at).limit(limit))
        items += [_operation_item(operation, now) for operation in operations]
    if "funding_start" in kinds:
        payments = await db.scalars(select(PaymentTransaction).where(*_funding_starts(), *_due(PaymentTransaction, now))
                                    .order_by(_last_checked(PaymentTransaction), PaymentTransaction.created_at)
                                    .limit(limit))
        items += [_funding_item(payment, now) for payment in payments]
    items.sort(key=lambda item: item.checked_at or EPOCH)  # both kinds: stable, each already in turn
    return items


async def any_due(db: AsyncSession, kinds) -> bool:
    """Whether the recovery sweep should ring the job that checks stuck actions of these kinds."""
    return bool(await due_outcomes(db, kinds=kinds, limit=1))


def _funding_starts() -> list:
    """Funding starts whose checkout link never came back: pending, with no provider id."""
    return [PaymentTransaction.status == PaymentTransactionStatus.PENDING, PaymentTransaction.external_payment_id.is_(None)]


def _due(model, now: datetime) -> list:
    return [or_(model.next_check_at.is_(None), model.next_check_at <= now), model.created_at <= now - STILL_RUNNING]


def _last_checked(model):
    return func.coalesce(model.checked_at, literal(EPOCH, DateTime(timezone=True)))


def _operation_item(operation: ExternalOperation, now: datetime, *, context: dict | None = None) -> StuckItem:
    age = _age(operation.created_at, now)
    return StuckItem(kind="operation", id=operation.id, action=operation.action, state=operation.state, age=age,
                     may_still_be_running=operation.state == "in_flight" and age < STILL_RUNNING,
                     context=context or {}, checked_at=_utc(operation.checked_at),
                     next_check_at=_utc(operation.next_check_at))


def _funding_item(payment: PaymentTransaction, now: datetime, *, context: dict | None = None) -> StuckItem:
    age = _age(payment.created_at, now)
    return StuckItem(kind="funding_start", id=payment.id, action="funding_start", state="pending", age=age,
                     may_still_be_running=age < STILL_RUNNING, context=context or {},
                     checked_at=_utc(payment.checked_at), next_check_at=_utc(payment.next_check_at))


def _operation_context(operation: ExternalOperation, clinics: dict) -> dict[str, str]:
    context = {"failure": operation.failure_code or "-"}
    if operation.action == "patient_create":
        if operation.resource_id in clinics:
            context["clinic"] = str(clinics[operation.resource_id])
    else:  # appointment_create, commslog, popup, crm_*: key is "<action>:<clinic id>:<...>"
        parts = operation.operation_key.split(":")
        if len(parts) >= 2:
            context["clinic"] = parts[1]
    return context


def _funding_context(payment: PaymentTransaction) -> dict[str, str]:
    amount = money_amount_string(amount_minor=payment.amount_minor, currency=payment.currency)
    return {"wallet": str(payment.wallet_id), "amount": f"{amount} {payment.currency}"}


# --------------------------------------------------------------- resolve

async def resolve(db: AsyncSession, item_id: UUID, *, happened: bool, resolved_by: str, note: str = "",
                  fields: dict | None = None, force: bool = False) -> str:
    """Record what the operator found at the provider. Returns a one-line summary."""
    resolved_by = (resolved_by or "").strip()
    if not resolved_by:
        raise InvalidRequest("Say who checked the provider (resolved_by)")

    operation = await db.scalar(select(ExternalOperation).where(ExternalOperation.id == item_id).with_for_update().limit(1))
    if operation:
        return await _resolve_operation(db, operation, happened=happened, resolved_by=resolved_by,
                                        note=note, fields=fields or {}, force=force)
    payment = await db.scalar(select(PaymentTransaction).where(PaymentTransaction.id == item_id).with_for_update().limit(1))
    if payment:
        return await _resolve_funding_start(db, payment, happened=happened, resolved_by=resolved_by,
                                            note=note, fields=fields or {}, force=force)
    raise NotFound("No stuck operation or funding start has that id")


def _check_not_running(created_at: datetime, *, running: bool, force: bool) -> None:
    if running and _age(created_at, _now()) < STILL_RUNNING and not force:
        raise Conflict("This call started less than 10 minutes ago and may still be running; wait, or use force")


def _success_result(action: str, fields: dict, resolved_by: str) -> dict:
    required = SUCCESS_FIELDS.get(action)
    if required is None:
        raise InvalidRequest(f"Unknown action '{action}'")
    missing = [name for name in required if not str(fields.get(name, "")).strip()]
    if missing:
        raise InvalidRequest(f"Provide {', '.join(missing)} from the provider")
    values = {}
    for name in required:
        if name not in INTEGER_FIELDS:
            values[name] = str(fields[name]).strip()
            continue
        # The same rule as OpenDental's own answers: a typo such as "0" or "-12" is refused,
        # never recorded as confirmed for a later retry to link or book with.
        number = exact_id(fields[name])
        if number is None:
            raise InvalidRequest(f"{name} must be OpenDental's number as shown there: plain digits, above 0")
        values[name] = number

    # Shape each result exactly as the workflow stores a real provider reply.
    if action in ("commslog", "popup"):
        return {"created": True}
    return values


async def _resolve_operation(db: AsyncSession, operation: ExternalOperation, *, happened: bool, resolved_by: str,
                             note: str, fields: dict, force: bool) -> str:
    if operation.state not in UNKNOWN_STATES:
        raise Conflict(f"This operation is already '{operation.state}'; nothing to resolve")
    _check_not_running(operation.created_at, running=operation.state == "in_flight", force=force)

    action = operation.action
    if happened:
        result = _success_result(action, fields, resolved_by)
        operation.result_encrypted = encrypt_json_secret(result)
        operation.state = "succeeded"
        operation.failure_code = None
    else:
        ExternalOperations.retire(operation, failure_code="operator_confirmed_not_done")

    record_audit(db, entity_type="external_operation", entity_id=operation.id,
                 action="operator_resolved_happened" if happened else "operator_resolved_not_done",
                 details={"operation": action, "resolved_by": resolved_by, "note": note})
    await db.commit()
    if happened:
        return "Recorded as done. The next retry of this action reuses the result instead of calling the provider."
    return "Recorded as not done. The next attempt calls the provider again."


def _closed_by(resolved_by: str, note: str) -> Actor:
    """Who the clinic's and the DSO's logs say closed it: FumiSync's own check, or our team
    with the tools. Who in our team, and why, stays with us (the actor's details)."""
    if resolved_by == AUTOMATIC_CHECK:
        return replace(FUMISYNC, details=(("by", AUTOMATIC_CHECK), ("note", note)))
    return support(resolved_by, note)


async def _resolve_funding_start(db: AsyncSession, payment: PaymentTransaction, *, happened: bool, resolved_by: str,
                                 note: str, fields: dict, force: bool) -> str:
    if payment.status != PaymentTransactionStatus.PENDING or payment.external_payment_id is not None:
        raise Conflict("This payment is not an unfinished funding start; nothing to resolve")
    _check_not_running(payment.created_at, running=True, force=force)

    record_audit(db, clinic_id=payment.clinic_id, entity_type="payment", entity_id=payment.id,
                 action="operator_resolved_happened" if happened else "operator_resolved_not_done",
                 details={"operation": "funding_start", "resolved_by": resolved_by, "note": note})

    if happened:
        # Link ToroForge's payment so the normal deposit verification can credit it.
        # Nothing is credited here: verify-deposit still checks the payment with ToroForge.
        txid = _success_result("funding_start", fields, resolved_by)["TX_ID"]
        ledger = await db.scalar(select(WalletLedgerEntry).where(
            WalletLedgerEntry.reference_type == "payment_transaction",
            WalletLedgerEntry.reference_id == str(payment.id),
            WalletLedgerEntry.entry_type == LedgerEntryType.TOP_UP,
            WalletLedgerEntry.direction == LedgerDirection.CREDIT,
        ).with_for_update().limit(1))
        payment.external_payment_id = txid
        payment.details = {**(payment.details or {}), "stage": "operator_linked_provider_payment"}
        if ledger:
            ledger.external_transaction_id = txid
        await db.commit()
        return f"Payment linked to ToroForge transaction {txid}; verify the deposit to credit the wallet."

    await ToroForgeFundingService(db, payment_client=None).record_verified_funding_failure(
        by=_closed_by(resolved_by, note),
        payment_transaction_id=payment.id,
        reason="Confirmed no payment was started at ToroForge",  # the customer's log reads it: no names
    )
    return "Funding start closed as failed; the wallet can start a new top-up."


# ------------------------------------------------------------ automatic

AUTOMATIC_CHECK = "automatic check"


@dataclass
class AutoResult:
    item: StuckItem
    finding: Finding
    outcome: str  # "resolved", "waiting", "needs a person", "error" or "not reached"
    summary: str


async def auto_resolve(db: AsyncSession, checks, *, kinds=OPERATIONS + FUNDING,
                       until: float | None = None) -> list[AutoResult]:
    """Check the stuck actions of these kinds that are due (due_outcomes) with their providers and
    resolve the clear ones. The worker's jobs run it every few minutes. until: the time.monotonic()
    after which no more are asked; those left are "not reached", and keep their place: the first
    asked on the next run.

    Unclear answers and provider errors are left for a later run (ASK_AGAIN_AFTER) or for a person;
    calls that may still be running, for the next run.
    """
    results = []
    for item in await due_outcomes(db, kinds=kinds):
        if until is not None and time.monotonic() >= until:
            finding = Finding(WAITING, "Its job ran out of time before asking: asked on the next run")
            results.append(AutoResult(item, finding, "not reached", finding.evidence))
            continue
        if item.age < STILL_RUNNING:
            finding = Finding(WAITING, "Started less than 10 minutes ago; it may still be running")
            results.append(AutoResult(item, finding, "waiting", finding.evidence))
            continue
        try:
            finding = await checks.check(item)
        except Exception as exc:  # one provider failing must not stop the other checks
            logger.warning("Automatic check failed for %s %s: %s", item.action, item.id, type(exc).__name__)
            await db.rollback()
            finding = Finding(UNCLEAR, f"Could not ask the provider ({type(exc).__name__})")
            results.append(await _ask_again_later(db, AutoResult(item, finding, "error", finding.evidence)))
            continue
        if finding.outcome in (WAITING, UNCLEAR):
            label = "waiting" if finding.outcome == WAITING else "needs a person"
            results.append(await _ask_again_later(db, AutoResult(item, finding, label, finding.evidence)))
            continue
        try:
            summary = await resolve(db, item.id, happened=finding.outcome == HAPPENED,
                                    resolved_by=AUTOMATIC_CHECK, note=finding.evidence, fields=finding.fields)
            results.append(AutoResult(item, finding, "resolved", summary))
        except ServiceError as exc:
            await db.rollback()
            results.append(await _ask_again_later(
                db, AutoResult(item, finding, "needs a person", f"Not resolved: {exc.detail}")))
        except Exception as exc:
            logger.exception("Automatic resolution failed for %s %s", item.action, item.id)
            await db.rollback()
            results.append(await _ask_again_later(
                db, AutoResult(item, finding, "error", f"Not resolved: {type(exc).__name__}")))
    return results


async def _ask_again_later(db: AsyncSession, result: AutoResult) -> AutoResult:
    """A stuck action was asked about and stays unknown: noted, so it goes behind the others, and
    asked again once ASK_AGAIN_AFTER its outcome has passed. Not noted (a database error): asked at
    the next run, as before."""
    now, item = _now(), result.item
    after = now + ASK_AGAIN_AFTER[result.outcome]
    try:
        if item.kind == "operation":
            await db.execute(update(ExternalOperation).where(
                ExternalOperation.id == item.id, ExternalOperation.state.in_(UNKNOWN_STATES))
                .values(checked_at=now, next_check_at=after).execution_options(synchronize_session=False))
        else:
            await db.execute(update(PaymentTransaction).where(PaymentTransaction.id == item.id, *_funding_starts())
                             .values(checked_at=now, next_check_at=after).execution_options(synchronize_session=False))
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Could not note when a stuck action is asked about again",
                         extra={"item_id": str(item.id), "kind": item.kind})
        return result
    return replace(result, item=replace(item, checked_at=now, next_check_at=after),
                   summary=f"{result.summary}; asked again from {after:%Y-%m-%d %H:%M} UTC")
