"""FumiSync's agreements: who accepted which version, and what each person still has to accept
(owner, 2026-12-15; the documents and their versions: app.domain.agreements).

- Every person accepts the Terms of Service and the Privacy Policy: ticked on the sign-up form
  and saved with the account, or on the one-time agreements screen.
- Every business signs the Business Associate Agreement once, through one of its admins: a DSO
  for itself and all its clinics, a standalone clinic for itself. Signed when the business is
  registered, or on the agreements screen by an admin of a business that has not signed yet.

Each acceptance is a final row of agreement_acceptances (migration f4a100000021). A BAA signature
is also a row of the business's audit log, so its team sees who signed it.
"""
import logging
from dataclasses import dataclass
from typing import Iterable
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import agreements as docs
from app.models.entities import AgreementAcceptance, Dso, RegisteredClinics, RoleAssignment, RoleType, ScopeType, Users
from app.schemas.api import (accept_agreements_request, agreement_in, baa_signature_in, business_baa_out,
                             workspace_item)
from app.services.audit_logs import Actor, record_event
from app.services.auth.login_attempts import get_client_ip
from app.services.errors import Conflict, InvalidRequest, NotFound, OperationFailed, PermissionDenied, ServiceError

logger = logging.getLogger(__name__)

UPDATED = "This agreement was updated while you were reading it. Reload the page to read the new version."
USER_AGENT_MAX = 512


@dataclass(frozen=True)
class Seen:
    """Where an acceptance came from: the address and browser of the request, kept as proof."""
    ip_address: str | None = None
    user_agent: str | None = None


NOT_SEEN = Seen()


def seen_from(request) -> Seen:
    address = get_client_ip(request)
    agent = (request.headers.get("user-agent") or "").strip()[:USER_AGENT_MAX]
    return Seen(ip_address=None if address == "unknown" else address, user_agent=agent or None)


@dataclass(frozen=True)
class Signer:
    """The person accepting, as they are now: read once, so a rolled-back try can be run again
    without reading the account in between."""
    user_id: UUID
    name: str
    email: str

    @classmethod
    def of(cls, user: Users) -> "Signer":
        return cls(user_id=user.id, name=user.full_name, email=user.email)

    @property
    def actor(self) -> Actor:
        return Actor("person", self.name, self.email, self.user_id)


@dataclass(frozen=True)
class Business:
    kind: str  # docs.DSO_BUSINESS | docs.CLINIC_BUSINESS
    id: UUID
    name: str


# ------------------------------------------------------------------ recording

async def add_personal(db: AsyncSession, *, signer: Signer, documents: Iterable[agreement_in], seen: Seen) -> list[str]:
    """Adds a row (uncommitted) for each of the person's own documents accepted in its current
    version and not accepted before. A version that is no longer current is not recorded: the
    person read older words, and is asked again. Returns the documents added."""
    wanted = {item.document for item in documents if docs.is_current(item.document, item.version)}
    if not wanted:
        return []
    already = {
        document for document, version in (await db.execute(
            select(AgreementAcceptance.document, AgreementAcceptance.version).where(
                AgreementAcceptance.user_id == signer.user_id,
                AgreementAcceptance.document.in_(wanted),
            ))).all()
        if docs.is_current(document, version)
    }
    added = sorted(wanted - already)
    for document in added:
        db.add(AgreementAcceptance(
            id=uuid4(), document=document, version=docs.CURRENT_VERSION[document], user_id=signer.user_id,
            signer_name=signer.name, signer_email=signer.email,
            ip_address=seen.ip_address, user_agent=seen.user_agent))
    return added


def add_baa(db: AsyncSession, *, signer: Signer, business: Business, signature: baa_signature_in,
            seen: Seen) -> AgreementAcceptance | None:
    """Adds the business's BAA signature (uncommitted), with its row in the business's audit log.
    None, and nothing added, when the version signed is no longer current."""
    if not docs.is_current(docs.BAA, signature.version):
        return None
    is_dso = business.kind == docs.DSO_BUSINESS
    row = AgreementAcceptance(
        id=uuid4(), document=docs.BAA, version=docs.CURRENT_VERSION[docs.BAA], user_id=signer.user_id,
        signer_name=signer.name, signer_email=signer.email, signer_title=signature.signer_title,
        dso_id=business.id if is_dso else None, clinic_id=None if is_dso else business.id,
        business_name=business.name, ip_address=seen.ip_address, user_agent=seen.user_agent)
    db.add(row)
    record_event(db, by=signer.actor, action="baa_signed", category="organization",
                 summary=f"Signed the {docs.TITLE[docs.BAA]} for {business.name}, as {signature.signer_title}",
                 target=business.name, dso_id=business.id if is_dso else None,
                 clinic_id=None if is_dso else business.id, entity_type="agreement", entity_id=row.id,
                 details={"version": row.version})
    return row


async def accept(db: AsyncSession, *, user: Users, payload: accept_agreements_request, seen: Seen) -> None:
    """The one-time agreements screen: the person's own documents, and the BAA of businesses they
    are an admin of. Anything already accepted in its current version is left as it is. A
    version that is no longer current is refused (409): the screen shows older words."""
    if any(not docs.is_current(item.document, item.version) for item in payload.accept) or any(
            not docs.is_current(docs.BAA, item.version) for item in payload.baa):
        raise Conflict(UPDATED)
    signer = Signer.of(user)
    # Two admins signing the same business's BAA at the same moment: the unique index refuses
    # the second, whose next try finds the first signature and leaves it.
    for attempt in (1, 2):
        try:
            await add_personal(db, signer=signer, documents=payload.accept, seen=seen)
            for item in payload.baa:
                business = await _business_to_sign(db, user_id=signer.user_id, kind=item.business_type,
                                                   business_id=item.business_id)
                if not await _signed_now(db, business):
                    add_baa(db, signer=signer, business=business, signature=item, seen=seen)
            await db.commit()
            break
        except IntegrityError as exc:
            await db.rollback()
            if attempt == 2:
                logger.error("Agreements could not be saved after a second try")
                raise OperationFailed("Unable to save your agreement. Try again in a moment.") from exc
        except ServiceError:
            await db.rollback()
            raise
        except SQLAlchemyError as exc:
            await db.rollback()
            logger.error("Agreements could not be saved (%s)", type(exc).__name__)
            raise OperationFailed("Unable to save your agreement. Try again in a moment.") from exc
    logger.info("Agreements accepted", extra={"user_id": str(signer.user_id),
                                               "documents": [item.document for item in payload.accept],
                                               "baa_businesses": [str(item.business_id) for item in payload.baa]})


async def _business_to_sign(db: AsyncSession, *, user_id: UUID, kind: str, business_id: UUID) -> Business:
    """The business whose BAA this person may sign: a DSO they are an admin of, or a clinic with no
    DSO that they own or are an admin of. A DSO's clinic is covered by its DSO's BAA."""
    if kind == docs.DSO_BUSINESS:
        dso = await db.get(Dso, business_id)
        if dso is None:
            raise NotFound("DSO not found")
        admin = await db.scalar(select(RoleAssignment.id).where(
            RoleAssignment.user_id == user_id, RoleAssignment.scope_type == ScopeType.DSO,
            RoleAssignment.dso_id == dso.id, RoleAssignment.role == RoleType.ADMIN,
            RoleAssignment.is_active.is_(True)).limit(1))
        if admin is None:
            raise PermissionDenied(f"Only an admin of {dso.name} can sign its {docs.TITLE[docs.BAA]}.")
        return Business(docs.DSO_BUSINESS, dso.id, dso.name)
    clinic = await db.get(RegisteredClinics, business_id)
    if clinic is None:
        raise NotFound("Clinic not found")
    if clinic.dso_id is not None:
        raise InvalidRequest(f"{clinic.clinic_name} is covered by its DSO's {docs.TITLE[docs.BAA]}.")
    admin = clinic.owner_id == user_id or await db.scalar(select(RoleAssignment.id).where(
        RoleAssignment.user_id == user_id, RoleAssignment.scope_type == ScopeType.CLINIC,
        RoleAssignment.clinic_id == clinic.id, RoleAssignment.role == RoleType.ADMIN,
        RoleAssignment.is_active.is_(True)).limit(1)) is not None
    if not admin:
        raise PermissionDenied(f"Only an admin of {clinic.clinic_name} can sign its {docs.TITLE[docs.BAA]}.")
    return Business(docs.CLINIC_BUSINESS, clinic.id, clinic.clinic_name)


async def _signed_now(db: AsyncSession, business: Business) -> bool:
    column = AgreementAcceptance.dso_id if business.kind == docs.DSO_BUSINESS else AgreementAcceptance.clinic_id
    return await db.scalar(select(AgreementAcceptance.id).where(
        AgreementAcceptance.document == docs.BAA, column == business.id,
        AgreementAcceptance.version == docs.CURRENT_VERSION[docs.BAA]).limit(1)) is not None


# -------------------------------------------------------------------- reading

async def my_agreements(db: AsyncSession, *, user_id: UUID) -> dict:
    """The person's own documents: those still to accept in their current version, and the last
    version of each they accepted."""
    rows = (await db.execute(
        select(AgreementAcceptance.document, AgreementAcceptance.version, AgreementAcceptance.accepted_at)
        .where(AgreementAcceptance.user_id == user_id, AgreementAcceptance.document.in_(docs.PERSONAL))
        .order_by(AgreementAcceptance.accepted_at.desc()))).all()
    latest: dict[str, dict] = {}
    current: set[str] = set()
    for document, version, accepted_at in rows:
        latest.setdefault(document, {"document": document, "version": version, "accepted_at": accepted_at})
        if docs.is_current(document, version):
            current.add(document)
    return {
        "needed": [{"document": document, "version": docs.CURRENT_VERSION[document]}
                   for document in docs.PERSONAL if document not in current],
        "accepted": [latest[document] for document in docs.PERSONAL if document in latest],
    }


async def add_workspace_baas(db: AsyncSession, workspaces: list[workspace_item]) -> None:
    """Fills in each workspace's business BAA: its DSO's, or the clinic's own when it has no DSO.
    can_sign: the person is an admin of that business in one of their workspaces (a DSO admin,
    or a standalone clinic's admin); a DSO clinic's team never signs for the DSO."""
    if not workspaces:
        return
    businesses: dict[tuple[str, UUID], dict] = {}
    for item in workspaces:
        key = (docs.DSO_BUSINESS, item.dso_id) if item.dso_id else (docs.CLINIC_BUSINESS, item.clinic_id)
        entry = businesses.setdefault(key, {"name": (item.dso_name if item.dso_id else item.clinic_name) or "",
                                            "can_sign": False})
        if item.role == "admin" and item.scope_type == key[0]:
            entry["can_sign"] = True
    dso_ids = [business_id for kind, business_id in businesses if kind == docs.DSO_BUSINESS]
    clinic_ids = [business_id for kind, business_id in businesses if kind == docs.CLINIC_BUSINESS]
    conditions = []
    if dso_ids:
        conditions.append(AgreementAcceptance.dso_id.in_(dso_ids))
    if clinic_ids:
        conditions.append(AgreementAcceptance.clinic_id.in_(clinic_ids))
    rows = (await db.scalars(select(AgreementAcceptance).where(
        AgreementAcceptance.document == docs.BAA, or_(*conditions))
        .order_by(AgreementAcceptance.accepted_at.desc()))).all()
    latest: dict[tuple[str, UUID], AgreementAcceptance] = {}
    signed_now: set[tuple[str, UUID]] = set()
    for row in rows:
        key = (docs.DSO_BUSINESS, row.dso_id) if row.dso_id else (docs.CLINIC_BUSINESS, row.clinic_id)
        latest.setdefault(key, row)
        if docs.is_current(docs.BAA, row.version):
            signed_now.add(key)
    for item in workspaces:
        key = (docs.DSO_BUSINESS, item.dso_id) if item.dso_id else (docs.CLINIC_BUSINESS, item.clinic_id)
        entry, last = businesses[key], latest.get(key)
        item.baa = business_baa_out(
            business_type=key[0], business_id=key[1], business_name=entry["name"],
            version=docs.CURRENT_VERSION[docs.BAA], signed=key in signed_now, can_sign=entry["can_sign"],
            signed_version=last.version if last else None, signed_by_name=last.signer_name if last else None,
            signed_by_title=last.signer_title if last else None, signed_at=last.accepted_at if last else None)
