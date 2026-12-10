"""Write intent before external side effects; never blindly retry uncertainty."""
import json
from uuid import uuid4
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.domain.errors import CredentialsRejected, RequestRefused
from app.models.entities import ExternalOperation
from app.security.encryption import hash_lookup, encrypt_json_secret, decode_json_secret
# The journal's outcomes are the core's own (app.domain.operations), not any provider's;
# they are re-exported here because callers have long imported them from this module.
from app.domain.operations import (  # noqa: F401  (re-exported)
    AlreadyRefused, DefinitiveRejection, OperationRequestMismatch, OutcomeNeedsPerson, OutcomeNotKnownYet,
    ReconciliationRequired, RequestNotSent,
)
from app.services.audit_logs import record_audit


def stored_request(operation: ExternalOperation) -> dict | None:
    """The request sent to the provider; None once applied, or for calls made before it was kept."""
    return decode_json_secret(operation.request_encrypted) if operation.request_encrypted else None


def request_fingerprint(request: dict) -> str:
    return hash_lookup(json.dumps(request, sort_keys=True, separators=(",", ":"), default=str))


class ExternalOperations:
    def __init__(self, db):
        self.db = db

    async def get(self, key):
        return await self.db.scalar(select(ExternalOperation).filter_by(operation_key=key).limit(1))

    async def confirmed_result(self, key):
        """The provider's result when the call is known to have happened, else None."""
        operation = await self.get(key)
        if operation and operation.state in {"succeeded", "applied"} and operation.result_encrypted:
            return decode_json_secret(operation.result_encrypted)
        return None

    async def active(self, resource_id, action):
        return await self.db.scalar(select(ExternalOperation).where(
            ExternalOperation.resource_id == resource_id, ExternalOperation.action == action,
            ExternalOperation.state.in_(["in_flight", "uncertain", "succeeded"]),
        ).limit(1))

    async def execute(self, *, key, resource_id, action, request, call, secrets=None):
        """Record the intent, call the provider once, record the result.

        Commits twice, its own rows only: the intent before the call (so a crash cannot
        lose it) and the result after. On failure it rolls the session back. The caller's
        own changes therefore must not be pending: commit or roll them back first.

        How a failed call is recorded decides what the next attempt may do:
        - not sent (RequestNotSent): the provider cannot have acted. The key is freed, so
          the next attempt sends it straight away.
        - refused (DefinitiveRejection): the provider said no. The same request is never
          sent again (AlreadyRefused); a new attempt with different details is.
        - turned down by a CRM or dental system (RequestRefused: a calendar it does not know, a
          field it will not take; CredentialsRejected: the clinic's key). It answered, so it did
          not act: the key is freed, as for one not sent, and the next attempt asks again once
          the clinic has set the cause right (Codex review #5, 2026-12-09). Unknown before, so a
          booking refused once waited for a check that could only find nothing.
        - anything else: unknown. Nothing is sent until someone, or a read of the
          provider's records, settles whether it happened (ReconciliationRequired)."""
        pending = [*self.db.new, *self.db.deleted, *(row for row in self.db.dirty if self.db.is_modified(row))]
        if pending:
            raise RuntimeError(f"Commit or roll back your changes before a journaled call ({action}): "
                               f"the journal commits, and would save {len(pending)} unrelated change(s) with it")
        fingerprint = request_fingerprint(request)
        operation = await self.get(key)
        if operation and operation.state == "failed":
            if operation.request_hash == fingerprint:
                raise AlreadyRefused("The provider already refused this exact request; sending it again would be "
                                     "refused the same way. Change it (for example, choose another username).")
            # A new attempt with different details. The refusal stays on record under a retired key.
            self.retire(operation, failure_code=operation.failure_code or "refused")
            record_audit(self.db, entity_type="external_operation", entity_id=operation.id,
                         action="new_attempt_after_refusal", details={"operation": action})
            await self.db.commit()
            operation = None
        if operation:
            if operation.request_hash != fingerprint:
                raise OperationRequestMismatch("Idempotency key was used for a different request")
            if operation.state in {"succeeded", "applied"}:
                return decode_json_secret(operation.result_encrypted)
            raise ReconciliationRequired("Existing external operation requires reconciliation")
        if await self.active(resource_id, action):
            raise ReconciliationRequired("An external operation for this resource requires reconciliation")
        operation = self._add_intent(key=key, resource_id=resource_id, action=action, request=request, secrets=secrets)
        try:
            await self.db.commit()  # durable before the provider can do anything
        except IntegrityError as exc:
            await self.db.rollback()
            raise ReconciliationRequired("Concurrent external operation requires reconciliation") from exc
        return await self.send(key, operation, call)

    async def prepare(self, *, key, resource_id, action, request, secrets=None) -> ExternalOperation:
        """The intent for a new call, added to the caller's transaction and not committed: the
        caller commits it together with its own rows, so neither is ever saved without the other
        (a pending transfer always has the entry recovery finds it by). Then call send().

        Unlike execute, it does not refuse pending changes: they are the rows that belong with
        this intent. For a key never used before."""
        if await self.get(key) is not None:
            raise ReconciliationRequired("This operation is already in the journal")
        if await self.active(resource_id, action):
            raise ReconciliationRequired("An external operation for this resource requires reconciliation")
        return self._add_intent(key=key, resource_id=resource_id, action=action, request=request, secrets=secrets)

    def _add_intent(self, *, key, resource_id, action, request, secrets) -> ExternalOperation:
        operation = ExternalOperation(id=uuid4(), operation_key=key, resource_id=resource_id,
                                      action=action, request_hash=request_fingerprint(request), state="in_flight",
                                      request_encrypted=encrypt_json_secret(json.loads(json.dumps(request, default=str))),
                                      secrets_encrypted=encrypt_json_secret(secrets))
        self.db.add(operation)
        record_audit(self.db,entity_type="external_operation",entity_id=operation.id,action="intent",
                     details={"resource_id":str(resource_id),"operation":action})
        return operation

    async def send(self, key, operation, call):
        """Call the provider once for an intent already committed, and record what came back
        (see execute for how a failure is recorded)."""
        try:
            result = await call()
        except BaseException as exc:
            # Cancellation/crashes must not authorize a replay either. A hard crash
            # leaves the already committed in_flight row, also blocked on replay.
            # Note: this rollback expires rows the caller loaded; callers that keep
            # using them afterwards reload them with database.reload_expired().
            await self.db.rollback()
            operation = await self.get(key)
            if operation:
                if isinstance(exc, RequestNotSent):
                    # Nothing left our server: free the key; the row stays as evidence.
                    self.retire(operation, failure_code=f"not_sent:{type(exc).__name__}")
                    outcome = "not_sent"
                elif isinstance(exc, (RequestRefused, CredentialsRejected)) and not isinstance(exc, DefinitiveRejection):
                    # The system answered no: it did not act. Free the key, as above.
                    self.retire(operation, failure_code=f"refused:{type(exc).__name__}")
                    outcome = "refused"
                else:
                    operation.state = "failed" if isinstance(exc, DefinitiveRejection) else "uncertain"
                    operation.failure_code = type(exc).__name__
                    outcome = operation.state
                record_audit(self.db,entity_type="external_operation",entity_id=operation.id,action=outcome,
                             status="failure",details={"failure_code":operation.failure_code})
                await self.db.commit()
            raise
        try:
            operation.result_encrypted = encrypt_json_secret(result)
            operation.state = "succeeded"
            record_audit(self.db,entity_type="external_operation",entity_id=operation.id,action="provider_confirmed")
            await self.db.commit()
        except Exception as exc:
            await self.db.rollback()
            raise ReconciliationRequired("Provider result requires reconciliation before retry") from exc
        return result

    async def mark_applied(self, key):
        """Caller commits this change atomically with its own local entity update."""
        operation = await self.get(key)
        if not operation or operation.state not in {"succeeded", "applied"}:
            raise ReconciliationRequired("External operation has no confirmed result")
        operation.state = "applied"
        operation.request_encrypted = None  # nothing left to look up; do not keep patient details
        record_audit(self.db,entity_type="external_operation",entity_id=operation.id,action="local_applied")

    @staticmethod
    def unknown(operation) -> bool:
        """The call was sent but nobody knows yet whether the provider acted on it."""
        return operation is not None and operation.state in {"in_flight", "uncertain"}

    @staticmethod
    def retire(operation, *, failure_code: str) -> None:
        """Closed as not done (checked, never sent, or refused and replaced by a new attempt).
        Frees the key so the next attempt calls the provider afresh; the row stays as
        evidence. The caller commits."""
        operation.state = "failed"
        operation.failure_code = failure_code
        operation.operation_key = f"{operation.operation_key}#retired-{uuid4().hex[:12]}"

    async def settle_from_provider_read(self, operation, *, result: dict | None, evidence: str) -> None:
        """Internal only: a read of the provider's own records settled an unknown call.
        result: what the call produced, or None when it was not done. Commits."""
        if result is None:
            self.retire(operation, failure_code="checked_not_done")
        else:
            operation.result_encrypted = encrypt_json_secret(result)
            operation.state = "succeeded"
            operation.failure_code = None
        record_audit(self.db, entity_type="external_operation", entity_id=operation.id,
                     action="checked_happened" if result is not None else "checked_not_done",
                     details={"operation": operation.action, "evidence": evidence})
        await self.db.commit()

    async def confirm_from_verified_read(self, key, result):
        """Internal only: caller must establish identity using a provider read."""
        operation = await self.get(key)
        if not operation or operation.state == "failed":
            raise ReconciliationRequired("Operation cannot be reconciled")
        operation.result_encrypted = encrypt_json_secret(result)
        operation.state = "succeeded"
        await self.db.commit()
