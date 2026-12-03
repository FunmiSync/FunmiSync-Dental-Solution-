"""Writing audit rows. Each joins the caller's transaction: no hidden commit, so a row is
saved with the change it describes, or not at all.

record_event writes a row of a DSO's or a clinic's own audit log: what they read about who
did what (services.audit_log_service reads them). record_audit writes a row for our team only:
the journal's steps, internal wallet saves.

Who did it is named as they were at the time, by name (their username) and email, or as
FumiSync itself: "FumiSync (automatic)" for what the app does on its own, "FumiSync support"
for what our team does with the tools (who in our team, and why, is kept for us in details).
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.infrastructure.cache.audit_log_cache import audit_log_scope
from app.infrastructure.cache.versioned import note_changed
from sqlalchemy import select

from app.models.entities import Audit_logs, AuditRowsAreFinal, RegisteredClinics, Users, Wallet
from app.security.encryption import encrypt_json_secret

__all__ = ["Actor", "AuditRowsAreFinal", "FUMISYNC", "person", "person_by_id", "record_audit", "record_event",
           "support", "money", "money_log", "wallet_label", "wallet_log"]

# What a log can be filtered by.
CATEGORIES = ("organization", "team", "money", "settings", "support")
# How it went (schemas.api.audit_log_row_out.result: anything else would fail the whole page).
STATUSES = ("success", "failed", "refused")


@dataclass(frozen=True)
class Actor:
    kind: str                     # person | fumisync | support
    name: str
    email: str | None = None
    user_id: UUID | None = None   # kept with the row; never sent to the frontend
    details: tuple = ()           # for our team: who in our team, and why

    @property
    def source(self) -> str:
        return {"person": "api", "fumisync": "system", "support": "tools"}[self.kind]


FUMISYNC = Actor("fumisync", "FumiSync (automatic)")


def person(user: Users) -> Actor:
    return Actor("person", user.username, user.email, user.id)


# Someone did it, but their account is gone: e.g. a transfer that arrives after its sender left.
REMOVED_MEMBER = Actor("person", "A removed member")


async def person_by_id(db, user_id: UUID | None) -> Actor:
    """The person with this id; FumiSync when there is none (the app acting on its own)."""
    if user_id is None:
        return FUMISYNC
    user = await db.get(Users, user_id)
    return person(user) if user is not None else REMOVED_MEMBER


def support(by: str, note: str = "") -> Actor:
    """Our team, through the tools. The log says "FumiSync support"; by and note are ours."""
    return Actor("support", "FumiSync support", details=(("by", by), ("note", note)))


def money(amount_minor: int, currency: str) -> str:
    return f"{amount_minor / 100:,.2f} {currency}"


async def wallet_label(db, wallet: Wallet) -> str:
    """How a log names a wallet: "the DSO's wallet", or "Harbour's wallet"."""
    if wallet.clinic_id is None:
        return "the DSO's wallet"
    name = await db.scalar(select(RegisteredClinics.clinic_name).where(RegisteredClinics.id == wallet.clinic_id))
    return f"{name}'s wallet"


def wallet_log(wallet: Wallet) -> dict:
    """A wallet's own events (created, KYC) are in its owner's log: its clinic's (also inside
    a DSO), or the DSO's for the DSO's wallet."""
    return {"clinic_id": wallet.clinic_id} if wallet.clinic_id else {"dso_id": wallet.dso_id}


def money_log(wallet: Wallet) -> dict:
    """Money is in the log of whoever runs it: the DSO, for its own wallet and its clinics'
    (they get money only by transfer from it); a stand-alone clinic, for its own. A DSO clinic's
    log has no money rows: its wallet ledger already shows what reached it."""
    return {"dso_id": wallet.dso_id} if wallet.dso_id else {"clinic_id": wallet.clinic_id}


def record_event(db, *, by: Actor, action: str, category: str, summary: str, entity_type: str, entity_id,
                 clinic_id: UUID | None = None, dso_id: UUID | None = None, target: str | None = None,
                 status: str = "success", details: dict | None = None) -> Audit_logs:
    """A row of a clinic's audit log (clinic_id), a DSO's (dso_id), or both.

    summary says what happened in a sentence, without who did it: the log shows who beside it
    (e.g. who "tola", summary "Invited ade@example.com as Staff"). status: success, failed or
    refused. The logs it is in are noted as changed: their cached pages are dropped once the
    row is committed (database.AppSession)."""
    if clinic_id is None and dso_id is None:
        raise ValueError("An audit log row belongs to a clinic's log, a DSO's, or both")
    if category not in CATEGORIES:
        raise ValueError(f"Unknown audit category {category!r}")
    if status not in STATUSES:
        raise ValueError(f"Unknown audit status {status!r}")
    row = Audit_logs(
        id=uuid4(), clinic_id=clinic_id, dso_id=dso_id, entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None, action=action, status=status,
        source=by.source, created_at=datetime.now(timezone.utc), shown=True, category=category, summary=summary,
        target=target, actor_kind=by.kind, actor_user_id=by.user_id, actor_name=by.name, actor_email=by.email,
        details={"encrypted": encrypt_json_secret({**dict(by.details), **(details or {})})})
    db.add(row)
    note_changed(db, *([audit_log_scope("clinic", clinic_id)] if clinic_id else []),
                 *([audit_log_scope("dso", dso_id)] if dso_id else []))
    return row


def record_audit(db, *, clinic_id=None, entity_type, entity_id, action,
                 status="success", source="api", details=None):
    """A row for our team only: no DSO or clinic log shows it."""
    row = Audit_logs(id=uuid4(), clinic_id=clinic_id, entity_type=entity_type,
                     entity_id=str(entity_id) if entity_id is not None else None,
                     action=action, status=status, source=source,
                     details={"encrypted":encrypt_json_secret(details or {})})
    db.add(row)
    return row


class Auditlogs:
    def __init__(self, clinic_id: UUID | None, db, source: str | None = None):
        self.db, self.clinic_id, self.source = db, clinic_id, source or "api"

    def log(self, *, entity_type, entity_id, action, status="success", details=None):
        return record_audit(self.db,clinic_id=self.clinic_id,entity_type=entity_type,
                            entity_id=entity_id,action=action,status=status,source=self.source,details=details)
