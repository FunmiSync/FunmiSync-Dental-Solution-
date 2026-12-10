"""Find and resolve outside actions whose outcome is unknown.

When a dental system or a CRM does not answer, ExternalOperations parks the action as
"uncertain" (or leaves it "in_flight" if the process died mid-call) and refuses to
repeat it, so a retry can never book twice. Funding starts whose checkout link never came back
are parked the same way, as pending payments with no provider id. Wallets and transfers are never
here: they are FumiSync's own ledger, with no outside call (owner, 2026-12-10).

It is settled automatically (owner, 2026-12-09: no command to run): the worker's sweep runs
auto_resolve() every few minutes from read-only provider checks (reconciliation_checks). What
stays unclear is left for a person, who checks the provider and records here what really happened:
- happened:  the stored result is reused, so nothing is sent again;
- not done:  the action is closed as failed, and a fresh attempt is allowed.
Every resolution is written to the audit log with who checked and why.
"""
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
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

    @property
    def where_to_check(self) -> str:
        return WHERE_TO_CHECK.get(self.action, "Check the provider for this action.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age(created_at: datetime, now: datetime) -> timedelta:
    if created_at.tzinfo is None:  # SQLite drops tzinfo; PostgreSQL keeps it
        created_at = created_at.replace(tzinfo=timezone.utc)
    return now - created_at


# ------------------------------------------------------------------ list

async def list_unknown_outcomes(db: AsyncSession, *, now: datetime | None = None) -> list[StuckItem]:
    now = now or _now()
    items: list[StuckItem] = []

    operations = (await db.scalars(
        select(ExternalOperation).where(ExternalOperation.state.in_(UNKNOWN_STATES)).order_by(ExternalOperation.created_at)
    )).all()
    for operation in operations:
        age = _age(operation.created_at, now)
        items.append(StuckItem(
            kind="operation", id=operation.id, action=operation.action, state=operation.state, age=age,
            may_still_be_running=operation.state == "in_flight" and age < STILL_RUNNING,
            context=await _operation_context(db, operation),
        ))

    payments = (await db.scalars(
        select(PaymentTransaction).where(
            PaymentTransaction.status == PaymentTransactionStatus.PENDING,
            PaymentTransaction.external_payment_id.is_(None),
        ).order_by(PaymentTransaction.created_at)
    )).all()
    for payment in payments:
        age = _age(payment.created_at, now)
        items.append(StuckItem(
            kind="funding_start", id=payment.id, action="funding_start", state="pending", age=age,
            may_still_be_running=age < STILL_RUNNING,
            context={"wallet": str(payment.wallet_id),
                     "amount": f"{money_amount_string(amount_minor=payment.amount_minor, currency=payment.currency)} {payment.currency}"},
        ))

    return items


async def _operation_context(db: AsyncSession, operation: ExternalOperation) -> dict[str, str]:
    context = {"failure": operation.failure_code or "-"}
    if operation.action == "patient_create":
        patient = await db.get(Patients, operation.resource_id)
        if patient:
            context["clinic"] = str(patient.clinic_id)
    else:  # appointment_create, commslog, popup, crm_*: key is "<action>:<clinic id>:<...>"
        parts = operation.operation_key.split(":")
        if len(parts) >= 2:
            context["clinic"] = parts[1]
    return context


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
    outcome: str  # "resolved", "waiting", "needs a person" or "error"
    summary: str


async def auto_resolve(db: AsyncSession, checks) -> list[AutoResult]:
    """Check every stuck action with its provider and resolve the clear ones. The worker's sweep
    runs it every few minutes.

    Unclear answers, provider errors and calls that may still be running are left
    untouched for the next run or for a person.
    """
    results = []
    for item in await list_unknown_outcomes(db):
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
            results.append(AutoResult(item, finding, "error", f"{finding.evidence}; checked again on the next run"))
            continue
        if finding.outcome in (WAITING, UNCLEAR):
            label = "waiting" if finding.outcome == WAITING else "needs a person"
            results.append(AutoResult(item, finding, label, finding.evidence))
            continue
        try:
            summary = await resolve(db, item.id, happened=finding.outcome == HAPPENED,
                                    resolved_by=AUTOMATIC_CHECK, note=finding.evidence, fields=finding.fields)
            results.append(AutoResult(item, finding, "resolved", summary))
        except ServiceError as exc:
            await db.rollback()
            results.append(AutoResult(item, finding, "needs a person", f"Not resolved: {exc.detail}"))
        except Exception as exc:
            logger.exception("Automatic resolution failed for %s %s", item.action, item.id)
            await db.rollback()
            results.append(AutoResult(item, finding, "error", f"Not resolved: {type(exc).__name__}"))
    return results
