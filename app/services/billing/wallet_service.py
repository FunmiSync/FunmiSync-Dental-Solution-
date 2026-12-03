from __future__ import annotations
import logging
import secrets
import string
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.exc import SQLAlchemyError, IntegrityError
from app.security.encryption import encrypt_secret, decode_secret, decode_json_secret, hash_lookup
from app.services.external_operations import ExternalOperations, ReconciliationRequired
from app.services.audit_logs import FUMISYNC, Actor, person_by_id, record_audit, record_event, wallet_label, wallet_log
from app.models.entities import Wallet, WalletStatus, WalletType, RegisteredClinics, Dso, WalletCreationRequest, ScopeType, WalletCreationRequestStatus
from app.infrastructure.providers.toroforge.exceptions import ToroForgeDuplicateNameError, ToroForgeWalletCreationError, ToroForgeValidationError
import asyncio 
from app.infrastructure.providers.toroforge.keystore_client import ToroForgeKeyStoreClient
from app.infrastructure.providers.toroforge.tns_client import ToroForgeTNSClient
from app.services.billing.types import ToroForgeProvisionWalletResult
from app.infrastructure.cache.toroforge_billing_cache import invalidate_billing_scope
from app.infrastructure.database import reload_expired


logger = logging.getLogger(__name__)

# A creation request unchanged this long is no longer being worked on: creating a wallet takes
# seconds, and each ToroForge call times out long before. A retry may then take it over.
STILL_RUNNING = timedelta(minutes=10)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def scope_wallet_query(wallet_type: WalletType, clinic_id: UUID | None, dso_id: UUID | None):
    """The one wallet of this type for the clinic or DSO; None for a type that has no scope."""
    if wallet_type == WalletType.CLINIC:
        return select(Wallet).where(Wallet.wallet_type == wallet_type, Wallet.clinic_id == clinic_id)
    if wallet_type == WalletType.DSO_TREASURY:
        return select(Wallet).where(Wallet.wallet_type == wallet_type, Wallet.dso_id == dso_id)
    return None


async def record_kyc_event(db: AsyncSession, wallet: Wallet, action: str, *, by: Actor,
                           status: str = "success", reason: str | None = None) -> None:
    """A KYC row in the wallet's own log: its clinic's, or its DSO's for the DSO's wallet.
    Here, not in kyc_service, because the "KYC verified" row is saved by update_wallet_password,
    with the new password; kyc_service writes the others."""
    label = await wallet_label(db, wallet)
    summary = {"kyc_started": f"Opened KYC for {label}",
               "kyc_verified": f"KYC verified for {label}",
               "kyc_refused": f"Was refused KYC for {label}: {reason}"}[action]
    record_event(db, by=by, action=action, category="money", summary=summary, status=status,
                 entity_type="wallet", entity_id=wallet.id, details={"reason": reason} if reason else None,
                 **wallet_log(wallet))


class ToroForgeWalletService:
    def __init__(
            self,
            db: AsyncSession,
            keystore_client : ToroForgeKeyStoreClient,
            tns_client: ToroForgeTNSClient
    ) -> None:
        
        self.operations = ExternalOperations(db)
        self.db = db
        self.keystore_client = keystore_client
        self.tns_client = tns_client

    async def create_and_provision_clinic_wallet(
            self,
            *, 
            clinic_id: UUID,
            username:str,
            idempotency_key: str,
            initiated_by_user_id:UUID | None = None, 
    ) -> ToroForgeProvisionWalletResult:

        logger.info(
            "ToroForge clinic wallet provisioning requested",
            extra={
                "clinic_id": str(clinic_id),
                "username": username,
                "wallet_type": WalletType.CLINIC.value,
            },
        )
        
        
        clinic = (
                await self.db.scalar(select(RegisteredClinics)
                .options(load_only(RegisteredClinics.id, RegisteredClinics.dso_id))
                .filter(RegisteredClinics.id == clinic_id).limit(1))
            )


        if not clinic:
            logger.warning(
                "ToroForge clinic wallet provisioning failed: clinic not found",
                extra={
                    "clinic_id": str(clinic_id),
                    "username": username,
                    "wallet_type": WalletType.CLINIC.value,
                },
            )
            raise ToroForgeWalletCreationError("Clinic not found ")

        return await self.create_and_provision_wallet_with_idempotency(
            idempotency_key = idempotency_key,
            scope_type = ScopeType.CLINIC,
            wallet_type=WalletType.CLINIC,
            username= username,
            clinic_id = clinic_id,
            dso_id= clinic.dso_id,
            initiated_by_user_id = initiated_by_user_id
            )
    


    async def create_and_provision_dso_wallet(
        self,
        *,
        dso_id: UUID,
        username:str,
        idempotency_key: str,
        initiated_by_user_id: UUID | None = None
         )-> ToroForgeProvisionWalletResult:
        
        logger.info(
            "ToroForge DSO wallet provisioning requested",
            extra={
                "dso_id": str(dso_id),
                "username": username,
                "wallet_type": WalletType.DSO_TREASURY.value,
            },
        )

        dso= (await self.db.scalar(select(Dso.id).filter(Dso.id == dso_id).limit(1)))

        if not dso:
            logger.warning(
                "ToroForge DSO wallet provisioning failed: dso not found",
                extra={
                    "dso_id": str(dso_id),
                    "username": username,
                    "wallet_type": WalletType.DSO_TREASURY.value,
                    "idempotency_key": idempotency_key
                },
            )
            raise ToroForgeWalletCreationError("DSO not found")
        
        return await self.create_and_provision_wallet_with_idempotency(
            idempotency_key = idempotency_key,
            scope_type= ScopeType.DSO,
            wallet_type=WalletType.DSO_TREASURY,
            clinic_id=None,
            dso_id=dso_id,
            username=username,
            initiated_by_user_id=initiated_by_user_id,
        )
    


    async def create_and_provision_wallet_with_idempotency(
            self,
            *,
            idempotency_key: str,
            scope_type: ScopeType,
            wallet_type: WalletType,
            clinic_id: UUID | None,
            dso_id: UUID | None,
            username: str,
            initiated_by_user_id: UUID | None = None
    )-> ToroForgeProvisionWalletResult:
        
        raw_key = idempotency_key.strip()
        normalized_key = f"wallet-create:{scope_type.value}:{clinic_id or dso_id}:{hash_lookup(raw_key)}" if raw_key else ""
        normalized_username = self.normalize_username(username)

        if not normalized_key:
            raise ToroForgeValidationError("Idempotency key is required")
        
        request_row = await self.db.scalar(select(WalletCreationRequest).filter(WalletCreationRequest.idempotency_key == normalized_key).limit(1))

        if request_row:
            self.ensure_same_wallet_creation_request(
                request_row = request_row,
                scope_type=scope_type,
                wallet_type=wallet_type,
                clinic_id=clinic_id,
                dso_id=dso_id,
                username=normalized_username
            )
            return await self.resolve_existing_wallet_creation_request(request_row=request_row)
        
        request_row = WalletCreationRequest(
            idempotency_key = normalized_key,
            scope_type=scope_type,
            clinic_id=clinic_id,
            dso_id=dso_id,
            wallet_type=wallet_type,
            username=normalized_username,
            initiated_by_user_id=initiated_by_user_id,
            status=WalletCreationRequestStatus.IN_PROGRESS,
            failure_reason=None
        )
        self.db.add(request_row)

        try:
            await self.db.commit()
            await self.db.refresh(request_row)

        except IntegrityError:
            await self.db.rollback()
            request_row = (
                await self.db.scalar(select(WalletCreationRequest).filter(WalletCreationRequest.idempotency_key== normalized_key).limit(1))
            )
            if not request_row:
                raise ToroForgeWalletCreationError(
                    "Unable to create or reload wallet creation request"
                )
            
            self.ensure_same_wallet_creation_request(
                request_row = request_row,
                scope_type = scope_type,
                wallet_type=wallet_type,
                clinic_id= clinic_id,
                dso_id= dso_id,
                username= normalized_username
            )
            return await self.resolve_existing_wallet_creation_request(request_row=request_row)

        return await self.provision_for_request(request_row)

    async def provision_for_request(self, request_row: WalletCreationRequest) -> ToroForgeProvisionWalletResult:
        """Create the request's wallet. The request's success is saved in the same commit that
        makes the wallet active; a failure the code sees marks the request failed."""
        log_ctx = {
            "idempotency_key": request_row.idempotency_key,
            "clinic_id": str(request_row.clinic_id) if request_row.clinic_id else None,
            "dso_id": str(request_row.dso_id) if request_row.dso_id else None,
            "wallet_type": request_row.wallet_type.value,
        }
        try:
            return await self.create_and_provision_wallet(
                username=request_row.username,
                wallet_type=request_row.wallet_type,
                clinic_id=request_row.clinic_id,
                dso_id=request_row.dso_id,
                request_row=request_row,
            )
        except Exception as exc:
            request_row.status = WalletCreationRequestStatus.FAILED
            request_row.failure_reason = str(exc)
            await self.commit_wallet_creation_request(
                request_row, action="saving failed wallet creation request", log_ctx=log_ctx)
            raise

    async def take_over_unfinished_request(self, request_row: WalletCreationRequest) -> ToroForgeProvisionWalletResult:
        """A retry of a request still "in progress".

        Changed in the last STILL_RUNNING, its attempt may be running now, so it is left alone.
        Older, the attempt has stopped (its worker was restarted, say) without saying how it
        ended: this retry claims the request and finishes it. Each ToroForge step is in the
        journal, so nothing already done is done again: no second key, no second name."""
        claimed = await self.db.execute(
            update(WalletCreationRequest)
            .where(WalletCreationRequest.id == request_row.id,
                   WalletCreationRequest.status == WalletCreationRequestStatus.IN_PROGRESS,
                   WalletCreationRequest.updated_at < _now() - STILL_RUNNING)
            .values(updated_at=_now())  # the claim holds it for another STILL_RUNNING
            .execution_options(synchronize_session=False))
        await self.db.commit()
        if claimed.rowcount != 1:
            raise ToroForgeValidationError("Wallet creation request is already in progress")
        await self.db.refresh(request_row)

        # Another request (a later click) may have finished the same wallet meanwhile.
        query = scope_wallet_query(request_row.wallet_type, request_row.clinic_id, request_row.dso_id)
        wallet = await self.db.scalar(query.limit(1)) if query is not None else None
        if (wallet and wallet.status == WalletStatus.ACTIVE and wallet.external_wallet_username == request_row.username
                and wallet.external_wallet_address and wallet.external_wallet_password_encrypted):
            request_row.status = WalletCreationRequestStatus.SUCCEEDED
            request_row.wallet_id = wallet.id
            request_row.failure_reason = None
            await self.commit_wallet_creation_request(
                request_row, action="saving wallet creation request finished by another request",
                log_ctx={"wallet_id": str(wallet.id)})
            return await self.resolve_existing_wallet_creation_request(request_row=request_row)
        return await self.provision_for_request(request_row)





    async def create_and_provision_wallet(
            self,
            *,
            username: str,
            wallet_type: WalletType,
            clinic_id: UUID | None,
            dso_id: UUID | None,
            request_row: WalletCreationRequest | None = None,
    ) -> ToroForgeProvisionWalletResult:
        """request_row: the creation request this attempt works for; marked succeeded in the
        commit that makes the wallet active."""
        normalized_username = self.normalize_username(username)
        log_ctx = {
            "wallet_type": wallet_type.value,
            "clinic_id": str(clinic_id) if clinic_id else None,
            "dso_id": str(dso_id) if dso_id else None,
            "username": normalized_username,
        }

        logger.info(
            "ToroForge wallet provisioning started",
            extra=log_ctx,
        )

        wallet_query = scope_wallet_query(wallet_type, clinic_id, dso_id)
        if wallet_query is None:
            logger.error(
                "ToroForge wallet provisioning failed: unsupported wallet type",
                extra=log_ctx,
            )
            raise ToroForgeWalletCreationError(f"Unsupported wallet type: {wallet_type}")
        
        wallet = await self.db.scalar(wallet_query.with_for_update().execution_options(populate_existing=True).limit(1))

        if wallet and wallet.status == WalletStatus.ACTIVE and wallet.external_wallet_address:
            logger.warning(
                "ToroForge wallet provisioning blocked: active wallet already exists",
                extra={**log_ctx, "wallet_id": str(wallet.id)},
            )
            raise ToroForgeWalletCreationError("Wallet already exists")
        
        if (wallet and wallet.external_wallet_username and wallet.external_wallet_username != normalized_username
                and await self.name_may_be_registered(wallet)):
            raise ToroForgeWalletCreationError("Wallet has partial external state for another username")
        # Otherwise the earlier name never reached TNS (taken at the check, refused, or never
        # sent), so a new username is simply a new attempt.
        if wallet and not wallet.external_wallet_address and not wallet.external_wallet_password_encrypted:
            raise ReconciliationRequired("Legacy pending wallet requires reconciliation before another key is created")

        if not wallet:
            wallet = Wallet(
                clinic_id= clinic_id,
                dso_id= dso_id,
                wallet_type = wallet_type,
                status = WalletStatus.PENDING,
                currency = "USD",
                cached_balance_minor = 0,
                auto_debit_enabled = True 
            )
            self.db.add(wallet)
            await self.commit_wallet(
                wallet,
                action= "creating local pending row",
                log_ctx = log_ctx,
                duplicate_error_message= "Wallet already exists"
            )
            logger.info(
                "ToroForge local wallet row created",
                extra={**log_ctx, "wallet_id": str(wallet.id)}
            )
        else:
            wallet.status = WalletStatus.PENDING
            wallet.failure_reason = None
            await self.commit_wallet(
                wallet,
                action= "resetting existing wallet row to pending",
                log_ctx={**log_ctx, "wallet_id": str(wallet.id)}
            )
            logger.info(
                "ToroForge existing wallet row reset to pending",
                extra={**log_ctx, "wallet_id": str(wallet.id)},
            )

        generated_password = decode_secret(wallet.external_wallet_password_encrypted) if wallet.external_wallet_password_encrypted else self.generate_wallet_password()
        encrypted_password = encrypt_secret(generated_password)
        external_address = wallet.external_wallet_address
        wallet.external_wallet_username = normalized_username
        wallet.external_wallet_password_encrypted = encrypted_password
        await self.commit_wallet(wallet, action="persisting provisioning credentials", log_ctx=log_ctx)

        try:
            logger.info(
                "ToroForge TNS availability check started",
                extra={**log_ctx, "wallet_id": str(wallet.id)},
            )
            if not await self.name_may_be_registered(wallet):
                # Also on a new attempt after a refused name: a taken name answers 409 here,
                # before anything is written.
                await self.tns_client.assert_name_available(username=normalized_username)

            logger.info(
                "ToroForge keystore creation started",
                extra={**log_ctx, "wallet_id": str(wallet.id)},
            )

            async def create_key():
                address = await self.keystore_client.create_keystore(password=generated_password)
                return {"address": address}

            if not external_address:
                key = f"wallet-keystore:{wallet.id}"
                result = await self.operations.execute(key=key, resource_id=wallet.id, action="wallet_keystore",
                    request={"username": normalized_username}, secrets={"password": generated_password}, call=create_key)
                external_address = result["address"]
                wallet.external_wallet_address = external_address
                await self.operations.mark_applied(key)
                await self.commit_wallet(wallet, action="saving external address before TNS", log_ctx=log_ctx)

            logger.info(
                "ToroForge keystore created",
                extra={
                    **log_ctx,
                    "wallet_id": str(wallet.id),
                    "external_wallet_address": external_address,
                },
            )

            logger.info(
                "ToroForge TNS setname started",
                extra={
                    **log_ctx,
                    "wallet_id": str(wallet.id),
                    "external_wallet_address": external_address,
                },
            )

            async def set_name():
                await self.tns_client.set_name(address=external_address, password=generated_password, username=normalized_username)
                return {"address": external_address, "username": normalized_username}

            name_key = f"wallet-tns:{wallet.id}"
            pending_name = await self.operations.get(name_key)
            if pending_name and pending_name.state in {"in_flight", "uncertain"}:
                resolved = await self.tns_client.get_address_for_name(username=normalized_username)
                if (resolved or "").lower() != external_address.lower():
                    raise ReconciliationRequired("Wallet naming requires reconciliation")
                await self.operations.confirm_from_verified_read(name_key, {"address": external_address, "username": normalized_username})
            await self.operations.execute(key=name_key, resource_id=wallet.id, action="wallet_tns",
                request={"address": external_address, "username": normalized_username}, call=set_name)
            await self.operations.mark_applied(name_key)
            await self.commit_wallet(wallet, action="saving confirmed TNS registration", log_ctx=log_ctx)

            logger.info(
                "ToroForge TNS setname completed",
                extra={
                    **log_ctx,
                    "wallet_id": str(wallet.id),
                    "external_wallet_address": external_address,
                    "tns username": username
                },
            )

            logger.info(
                "ToroForge wallet verification started",
                extra={
                    **log_ctx,
                    "wallet_id": str(wallet.id),
                    "external_wallet_address": external_address,
                },
            )


            verified = await self.verify_wallet_with_retry(
                address=external_address,
                password=generated_password,
                wallet_id=wallet.id,
                log_ctx=log_ctx,
                )


            if not verified:
                logger.error(
                    "ToroForge wallet verification failed after creation",
                    extra={
                        **log_ctx,
                        "wallet_id": str(wallet.id),
                        "external_wallet_address": external_address,
                    },
                )
                raise ToroForgeWalletCreationError(
                    "ToroForge wallet verification failed after creation"
                )

        except ToroForgeDuplicateNameError:
            await self.mark_wallet_failed(
                wallet,
                reason = "ToroForge username is already taken",
                external_address = external_address,
                encrypted_password = encrypted_password if external_address else None,
                log_ctx = log_ctx
            )
            logger.warning(
                "ToroForge wallet provisioning failed: username already taken",
                extra={**log_ctx, "wallet_id": str(wallet.id)},
            )
            raise

        except ToroForgeValidationError as exc:
            await self.mark_wallet_failed(
                wallet,
                reason=str(exc),
                external_address=external_address,
                encrypted_password=encrypted_password if external_address else None,
                log_ctx=log_ctx,
            )
            logger.warning(
                "ToroForge wallet provisioning failed due to validation error",
                extra={
                    **log_ctx,
                    "wallet_id": str(wallet.id),
                    "external_wallet_address": external_address,
                },
            )
            raise

        except Exception as exc :
            await self.mark_wallet_failed(
                wallet,
                reason=str(exc),
                external_address=external_address,
                encrypted_password=encrypted_password if external_address else None,
                log_ctx=log_ctx,
            )
            logger.exception(
                "ToroForge wallet provisioning failed",
                extra={
                    **log_ctx,
                    "wallet_id": str(wallet.id),
                    "external_wallet_address": external_address,
                },
            )
            raise

        wallet.external_wallet_address = external_address
        wallet.external_wallet_username = normalized_username
        wallet.external_wallet_password_encrypted = encrypted_password
        wallet.status = WalletStatus.ACTIVE
        wallet.failure_reason = None
        if request_row is not None:
            # Saved together. Saved apart, a worker stopping in between would leave a working
            # wallet whose request answers every retry with "in progress".
            request_row.status = WalletCreationRequestStatus.SUCCEEDED
            request_row.wallet_id = wallet.id
            request_row.failure_reason = None

        record_event(self.db, by=await person_by_id(self.db, request_row.initiated_by_user_id) if request_row else FUMISYNC,
                     action="wallet_created", category="money", summary=f"Created the wallet {normalized_username}",
                     target=normalized_username, entity_type="wallet", entity_id=wallet.id, **wallet_log(wallet))

        await self.commit_wallet(
            wallet,
            action="saving successful ToroForge wallet provisioning",
            log_ctx={
                **log_ctx,
                "wallet_id": str(wallet.id),
                "external_wallet_address": external_address,
            },
        )

        logger.info(
            "ToroForge wallet provisioning completed successfully",
            extra={
                **log_ctx,
                "wallet_id": str(wallet.id),
                "external_wallet_address": wallet.external_wallet_address,
            },
        )

        if wallet.external_wallet_address is None:
            raise ToroForgeWalletCreationError(
                "ToroForge wallet provisioning completed without an external wallet address"
            )
        
        if wallet.external_wallet_username is None:
            raise ToroForgeWalletCreationError(
                "ToroForge wallet provisioning completed without an external wallet username"
            )

        external_wallet_address = wallet.external_wallet_address
        external_wallet_username = wallet.external_wallet_username

        return ToroForgeProvisionWalletResult(
             wallet_id=wallet.id,
             external_wallet_address= external_wallet_address, # type: ignore
             external_wallet_username= external_wallet_username, # type: ignore
        )


    

    async def verify_wallet_with_retry(
            self,
            *,
            address: str,
            password: str,
            wallet_id: UUID,
            log_ctx : dict,
            attempts: int = 3,
            delay_seconds: float = 2.0
    ) -> bool:
        
        for attempt in range(1, attempts + 1):
            try:
                verified = await self.keystore_client.verify_key(
                    address=address,
                    password=password
                )
            except ToroForgeValidationError:
                raise


            if verified:
                logger.info(
                    "ToroForge wallet verification passed",
                    extra={
                        **log_ctx,
                        "wallet_id": str(wallet_id),
                        "external_wallet_address": address,
                        "attempt": attempt,
                    },
                )
                return True

            if attempt < attempts:
                logger.warning(
                    "ToroForge wallet verification returned false; retrying",
                    extra={
                        **log_ctx,
                        "wallet_id": str(wallet_id),
                        "external_wallet_address": address,
                        "attempt": attempt,
                        "max_attempts": attempts,
                    },
                )
                await asyncio.sleep(delay_seconds)

        return False


    def ensure_same_wallet_creation_request(
        self,
        *,
        request_row: WalletCreationRequest,
        scope_type: ScopeType,
        wallet_type: WalletType,
        clinic_id: UUID | None,
        dso_id: UUID | None,
        username: str 
    ) -> None:
        if (
            request_row.scope_type != scope_type
            or request_row.wallet_type != wallet_type
            or request_row.clinic_id != clinic_id
            or request_row.dso_id != dso_id
            or request_row.username != username
        ):
            raise ToroForgeValidationError( "Idempotency Key was already used for a different wallet creation request")



    async def resolve_existing_wallet_creation_request(
            self,
            *,
            request_row: WalletCreationRequest
    ) :
        
        if request_row.status == WalletCreationRequestStatus.IN_PROGRESS:
            return await self.take_over_unfinished_request(request_row)
        if request_row.status == WalletCreationRequestStatus.FAILED:
            raise ToroForgeWalletCreationError(
                request_row.failure_reason
                or "Wallet creation previously failed for this idempotency key"
            )

        if not request_row.wallet_id:
            raise ToroForgeWalletCreationError(
                "Successful wallet creation request has no wallet reference"
            )
        
        wallet = await self.db.scalar(select(Wallet).filter(Wallet.id == request_row.wallet_id).limit(1))
        if  not wallet:
            raise ToroForgeWalletCreationError(
                "Wallet referenced by wallet creation request was not found"
            )

        if (
            wallet.external_wallet_address is None
            or wallet.external_wallet_username is None
            or wallet.external_wallet_password_encrypted is None
        ):
            raise ToroForgeWalletCreationError(
                "Wallet referenced by wallet creation request is incomplete"
            )

        return ToroForgeProvisionWalletResult(
            wallet_id=wallet.id,
            external_wallet_address=wallet.external_wallet_address,
            external_wallet_username=wallet.external_wallet_username
        )


    async def mark_wallet_failed(
            self,
            wallet: Wallet,
            *,
            reason: str,
            external_address: str | None,
            encrypted_password: str | None,
            log_ctx: dict
    ) -> None:
        # A failed provider call rolls the session back, expiring the wallet row.
        await reload_expired(self.db, wallet)
        wallet.status = WalletStatus.FAILED
        wallet.failure_reason = reason

        if external_address:
            wallet.external_wallet_address = external_address

        if encrypted_password:
            wallet.external_wallet_password_encrypted = encrypted_password

        await self.commit_wallet(
            wallet,
            action="persisting failed ToroForge wallet state",
            log_ctx={**log_ctx, "wallet_id": str(wallet.id), "external_wallet_address": external_address},
        )



    async def name_may_be_registered(self, wallet: Wallet) -> bool:
        """Whether this wallet's name may already be registered in TNS: its naming call went
        through, or its outcome is not known yet. A name taken at the check, refused by
        ToroForge, or never sent was not registered."""
        naming = await self.operations.get(f"wallet-tns:{wallet.id}")
        return naming is not None and naming.state in {"in_flight", "uncertain", "succeeded", "applied"}

    async def commit_wallet(
            self,
            wallet: Wallet,
            *,
            action: str,
            log_ctx: dict,
            duplicate_error_message: str | None = None,
            audit_source: str = "api",
            audit_details: dict | None = None,
    ) -> None:
        try:
            if isinstance(wallet, Wallet):
                record_audit(self.db,clinic_id=wallet.clinic_id,entity_type="wallet",entity_id=wallet.id,
                             action=action,source=audit_source,
                             details={"dso_id":str(wallet.dso_id) if wallet.dso_id else None,**(audit_details or {})})
            await self.db.commit()
            await self.db.refresh(wallet)
            await invalidate_billing_scope(clinic_id=wallet.clinic_id, dso_id=wallet.dso_id)
        except IntegrityError as exc:
            await self.db.rollback()
            logger.exception(
                "ToroForge wallet database integrity error",
                extra={**log_ctx, "action": action},
            )
            if duplicate_error_message:
                raise ToroForgeWalletCreationError(duplicate_error_message) from exc
            raise ToroForgeWalletCreationError(
                f"Database integrity error while {action}"
            ) from exc
        
        except SQLAlchemyError as exc:
            await self.db.rollback()
            logger.exception(
                "ToroForge wallet database commit failed",
                extra={**log_ctx, "action": action},
            )
            raise ToroForgeWalletCreationError(
                f"Database error while {action}"
            ) from exc
        

    async def commit_wallet_creation_request(
            self,
            request_row: WalletCreationRequest,
            *,
            action:str, 
            log_ctx: dict
    )-> None:
        
        try:
            await self.db.commit()
            await self.db.refresh(request_row)
        except SQLAlchemyError as exc:
            await self.db.rollback()
            logger.exception(
                "ToroForge wallet creation request commit failed",
                extra={**log_ctx, "action": action},
            )
            raise ToroForgeWalletCreationError(
                f"Database error while {action}"
            ) from exc


    def normalize_username(
            self,
            username: str 
    ) -> str:
        
        normalized = username.strip().lower()
        if not normalized:
            logger.warning("ToroForge username validation failed: empty username")
            raise ToroForgeWalletCreationError("Wallet username is required")
        return normalized


    
    def generate_wallet_password(
            self,
            *, 
            length: int = 32,   
    ) -> str:
        alphabet = string.ascii_letters + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(length))


    
    async def update_wallet_password(self, *, wallet_id: UUID, source: str, why: dict,
                                     verified_by: Actor | None = None) -> bool:
        """Give the wallet a new password. The wallets are custodial: customers never hold the
        password. FumiSync makes it, keeps it encrypted and uses it for them; it is shown once,
        for KYC (kyc_service). No route calls this. It runs when KYC is first verified
        (kyc_service, source "system") and from our team's tool (tools.wallet_password,
        source "tools"). `source` and `why` go to the wallet's audit log.

        verified_by: the KYC check that saw KYC verified, and who ran it. The wallet is also
        marked verified, and its log's "KYC verified" row written, in the same save as the new
        password: a wallet is never verified while it still has the password shown for KYC, nor
        without its row (a retry would not write it: the wallet would already be verified). If
        the wallet is verified already, another check has just done all this: nothing is
        changed and False is returned. Otherwise True, once the new password is saved.

        The journal makes sure only one new password is ever in flight: a second call that
        finds one whose outcome is unknown finishes it (when ToroForge confirms the new
        password works) or raises ReconciliationRequired."""
        wallet = await self.db.scalar(select(Wallet).filter(Wallet.id == wallet_id).with_for_update().execution_options(populate_existing=True).limit(1))
        if wallet and verified_by is not None and wallet.kyc_verified:
            await self.db.commit()  # ends the row lock
            return False
        if not wallet or not wallet.external_wallet_address or not wallet.external_wallet_password_encrypted:
            raise ToroForgeValidationError("Wallet has no issued credentials")
        pending = await self.operations.active(wallet.id, "wallet_password_rotation")
        if pending:
            key, candidate = await self._confirm_rotation_in_doubt(wallet, pending)
            action = "recovering confirmed password rotation"
        else:
            key, candidate = await self._rotate_password(wallet)
            action = "saving rotated credentials"
        wallet.external_wallet_password_encrypted = encrypt_secret(candidate)
        if verified_by is not None:  # all in the same save as the new password
            wallet.kyc_verified = True
            await record_kyc_event(self.db, wallet, "kyc_verified", by=verified_by)
        await self.operations.mark_applied(key)
        await self.commit_wallet(wallet, action=action, log_ctx={"wallet_id": str(wallet.id)},
                                 audit_source=source, audit_details=why)
        return True

    async def _rotate_password(self, wallet: Wallet) -> tuple[str, str]:
        """Ask ToroForge to change the password, through the journal. Returns (journal key, new password)."""
        old_password = decode_secret(wallet.external_wallet_password_encrypted)
        candidate = self.generate_wallet_password()
        key = f"wallet-password:{wallet.id}:{uuid4()}"
        async def rotate():
            return await self.keystore_client.update_key_password(address=wallet.external_wallet_address,
                old_password=old_password, new_password=candidate)
        await self.operations.execute(key=key, resource_id=wallet.id, action="wallet_password_rotation",
            request={"address": wallet.external_wallet_address}, secrets={"new_password": candidate}, call=rotate)
        return key, candidate

    async def _confirm_rotation_in_doubt(self, wallet: Wallet, pending) -> tuple[str, str]:
        """A change sent earlier whose outcome is unknown. Returns (journal key, new password)
        once ToroForge shows the new password works; until then, ReconciliationRequired."""
        candidate = (decode_json_secret(pending.secrets_encrypted) or {}).get("new_password")
        if not candidate:
            raise ReconciliationRequired("Password rotation requires reconciliation")
        if pending.state != "succeeded":
            # Only a read proving the NEW credential works can confirm recovery.
            # The old password working does not prove a delayed write failed.
            try:
                verified = await self.keystore_client.verify_key(address=wallet.external_wallet_address, password=candidate)
            except Exception as exc:
                raise ReconciliationRequired("Password rotation requires reconciliation") from exc
            if not verified:
                raise ReconciliationRequired("Password rotation requires reconciliation")
            await self.operations.confirm_from_verified_read(pending.operation_key, {"result": True})
        return pending.operation_key, candidate
