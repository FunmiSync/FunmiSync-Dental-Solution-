"""Rows a dental system sent that FumiSync could not read: held for our team, never dropped (owner,
2026-12-16).

Where they come from: Open Dental's webhook (a clinic's, or a DSO's shared database's), NexHealth's
(a change, or a whole message), the 30-minute read of NexHealth's changes, and a clinic's first
load. Each intake reads every row on its own: the rows it can read go on as before, the ones it
cannot are held here. One bad row never stops the rest of its batch.

- Held before the delivery is answered: in the same commit as the rest, or before it. If the row
  cannot be saved, the delivery is answered 500, so the sender sends it again (OperationFailed).
- Encrypted: the row is a patient's appointment. Its reason is in FumiSync's words only, never the
  row's values (sanitize). Our team sees its shape (field names and kinds), never its values.
- Whose: the clinic's, or the DSO's when its shared database's row does not say which clinic, or
  nobody's when a NexHealth message does not say which practice. Our team reaches a row only by
  naming whose it is (Whose): a clinic's row is never touched by a command about another.
- A copy sent again (a sender retrying) adds to the row it copies (copies), not a second row.
- Our team is told: one internal alert per clinic while it has rows held (QUARANTINED), another
  when one is about to be removed unread (QUARANTINE_EXPIRING), and one when one was
  (QUARANTINE_EXPIRED, closed by tools.quarantine acknowledge). Nobody's rows: the worker's log.
  A mark the sweep sets (escalated, expired) is saved in the commit that saves its alert, or
  neither is; and rows held with no alert open for them are told of again by the sweep.
- Replayed by our team once the reader is fixed (tools.quarantine replay), through the same intake
  as a delivery: the changes join the clinic's line, dated when the row first arrived, and marked
  replayed. So the line reads the appointment again from the dental system before it changes the
  CRM, a newer change already synced wins (older_than_applied), a change made in the CRM since stays
  (against_the_crm), and a booking is made once (the journal; the first load's match). Only one
  replay takes a row at a time (a held row is claimed in one statement).
- Settled: recovered once every change it put in the line went through (the sweep checks), and its
  payload removed; dropped by our team; expired after settings.quarantine_keep_days (14), our team
  told QUARANTINE_EXPIRING days before. A row past that time is never replayed. A replayed row
  expires as handed over only once the line's changes it made are found saved; otherwise it is
  removed unread, and our team is told. Every step is in the audit log, for our team only.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.config import settings
from app.domain.errors import UnexpectedAnswer
from app.models.entities import (
    ClinicFirstLoad, DsoPracticeFeed, InboundEvent, QuarantinedRow, RegisteredClinics, SyncAlert,
)
from app.security.encryption import decode_json_secret, encrypt_json_secret, hash_lookup
from app.services import sync_alerts
from app.services.audit_logs import record_audit
from app.services.clinic_health import as_utc
from app.services.errors import OperationFailed

logger = logging.getLogger(__name__)

CHANGES, MESSAGE, FIRST_LOAD = "changes", "message", "first_load"
HELD, REPLAYING, RECOVERED, EXPIRED, DROPPED = "held", "replaying", "recovered", "expired", "dropped"
OPEN = (HELD, REPLAYING)
STATES = (HELD, REPLAYING, RECOVERED, EXPIRED, DROPPED)
# What a reader raises on a row it cannot read. Never a database error: that refuses the delivery.
UNREADABLE = (UnexpectedAnswer, TypeError, ValueError, KeyError, AttributeError)
NEXHEALTH = "nexhealth"  # a message naming no practice of ours: the sender is all that is known
ESCALATE_BEFORE = timedelta(days=3)  # our team is told this long before a row is removed unread
CLAIM_FOR = timedelta(minutes=15)    # a replay that put nothing in the line by then died on the way
GONE_THROUGH = ("processed", "superseded")  # a change of the line that is done with
# Our team's alerts (internal: the clinic never sees them).
QUARANTINED = "quarantined_rows"
QUARANTINE_EXPIRING = "quarantine_expiring"
QUARANTINE_EXPIRED = "quarantine_expired"
ENTITY = "quarantined_row"

_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"|`[^`]*`")
_DIGITS = re.compile(r"\d+")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def keep_for() -> timedelta:
    return timedelta(days=settings.quarantine_keep_days)


def escalate_before() -> timedelta:
    """Three days before a row is removed, or half the time it is kept if that is shorter."""
    return min(ESCALATE_BEFORE, keep_for() / 2)


# ------------------------------------------------------------------ whose a row is

@dataclass(frozen=True)
class Whose:
    """A clinic's rows, a DSO's (its shared database's, clinic not known), or nobody's (neither)."""
    clinic_id: UUID | None = None
    dso_id: UUID | None = None

    def __post_init__(self):
        if self.clinic_id is not None and self.dso_id is not None:
            raise ValueError("A held row is a clinic's or a DSO's, not both")

    def where(self) -> list:
        return [QuarantinedRow.clinic_id.is_(None) if self.clinic_id is None
                else QuarantinedRow.clinic_id == self.clinic_id,
                QuarantinedRow.dso_id.is_(None) if self.dso_id is None else QuarantinedRow.dso_id == self.dso_id]

    @property
    def subject(self) -> str:
        return f"dso:{self.dso_id}" if self.dso_id is not None else "clinic"

    @property
    def tool_scope(self) -> str:
        if self.clinic_id is not None:
            return f"--clinic {self.clinic_id}"
        return f"--dso {self.dso_id}" if self.dso_id is not None else "--unattributed"

    @staticmethod
    def of(row: QuarantinedRow) -> "Whose":
        return Whose(row.clinic_id, row.dso_id)


# ------------------------------------------------------------------ what a replay hands the intake

@dataclass
class Replay:
    """A held row going through its intake again. received_at: when it first reached FumiSync, so
    a change synced since is newer and wins. event_ids: the line's changes it made, saved with each.
    outcome: what the intake made of it when it put nothing in the line (handled)."""
    row_id: UUID
    received_at: datetime
    replayed_at: datetime
    event_ids: list[str] = field(default_factory=list)
    outcome: str | None = None


def handled(replay: Replay | None, outcome: str) -> None:
    """The intake says what became of a replayed row it put nothing in the line for: needed nothing
    (the CRM shows it already, another clinic's row), or settled a write. Only then is the row
    recovered without a change in the line: an intake that says nothing leaves it held (review,
    2026-12-16: a message for a practice no longer linked was ignored, and its row removed as
    recovered)."""
    if replay is not None:
        replay.outcome = outcome


class StillUnreadable(Exception):
    """A replayed row the intake still cannot read."""

    def __init__(self, error: BaseException):
        super().__init__(type(error).__name__)
        self.error = error


class NotNow(Exception):
    """A replayed row the intake does not take now (the clinic is switched off): it stays held."""


class Superseded(Exception):
    """A replayed row nothing needs any more (its first load started again and read it anew)."""


async def note_event(db, replay: Replay, event_id: UUID) -> None:
    """In the transaction that saves the line's change: the held row knows it, or neither is saved."""
    await db.execute(update(QuarantinedRow).where(QuarantinedRow.id == replay.row_id)
                     .values(event_ids=[*replay.event_ids, str(event_id)])
                     .execution_options(synchronize_session=False))


def saved_event(replay: Replay | None, event_id: UUID) -> None:
    """After that transaction's commit."""
    if replay is not None:
        replay.event_ids.append(str(event_id))


# ------------------------------------------------------------------ why, in our words

def sanitize(error: BaseException) -> str:
    """Why a row could not be read, without anything it holds. FumiSync's own words name fields,
    never their values; anything quoted or numeric is taken out all the same. Other errors (Python's
    own, which may repeat a value) are named by their kind only."""
    kind = type(error).__name__
    words = str(error).strip() if isinstance(error, UnexpectedAnswer) else ""
    if words:
        words = re.sub(r"\s+", " ", _DIGITS.sub("#", _QUOTED.sub("…", words)))
        return f"{kind}: {words}"[:300]
    return f"{kind}: the row is not in the shape FumiSync reads"


def shape(value: Any, depth: int = 0) -> Any:
    """What a row is made of, for our team: its field names and the kind of each value, never a
    value."""
    if isinstance(value, dict):
        if depth >= 4:
            return "object"
        return {str(key)[:60]: shape(item, depth + 1) for key, item in list(value.items())[:80]}
    if isinstance(value, list):
        if not value:
            return []
        return [shape(value[0], depth + 1)] + ([f"… {len(value)} items"] if len(value) > 1 else [])
    return "null" if value is None else type(value).__name__


def message_payload(body: bytes) -> dict:
    return {"body": base64.b64encode(body).decode()}


def message_body(payload: dict) -> bytes:
    return base64.b64decode(payload["body"])


# ------------------------------------------------------------------ holding

async def hold_changes(db, *, rows: list[tuple[dict, BaseException]], provider: str,
                       clinic: RegisteredClinics | None = None, dso_id: UUID | None = None, source: str = CHANGES,
                       first_load_read_at: datetime | None = None, commit: bool = True) -> int:
    """Hold rows a dental system's changes or first load held that could not be read. One commit
    for all of them (commit=False: the caller's). Raises OperationFailed when they cannot be saved,
    so the delivery is refused and sent again. How many were new."""
    whose = Whose(clinic.id if clinic is not None else None, dso_id)
    try:
        new = 0
        for payload, error in rows:
            new += await _hold_one(db, whose, source=source, provider=provider, payload=payload,
                                   reason=sanitize(error), first_load_read_at=first_load_read_at)
        if commit:
            await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception("Could not hold rows FumiSync cannot read", extra=_log(whose))
        raise OperationFailed("Unable to keep the rows FumiSync cannot read") from exc
    logger.warning("Rows FumiSync cannot read are held for our team",
                   extra={**_log(whose), "source": source, "rows": len(rows), "new": new})
    return new


async def hold_message(db, *, body: bytes, error: BaseException, clinic: RegisteredClinics | None,
                       provider: str) -> int:
    """Hold a whole NexHealth message that could not be read or placed. Commits."""
    return await hold_changes(db, rows=[(message_payload(body), error)], provider=provider, clinic=clinic,
                              source=MESSAGE)


async def _hold_one(db, whose: Whose, *, source: str, provider: str, payload: Any, reason: str,
                    first_load_read_at: datetime | None) -> int:
    at = _now()
    fingerprint = _fingerprint(whose, source, payload, first_load_read_at)
    if not await _add_to_copy(db, fingerprint, at):
        row = QuarantinedRow(id=uuid4(), clinic_id=whose.clinic_id, dso_id=whose.dso_id, source=source,
                             provider=(provider or "unknown")[:30], fingerprint=fingerprint,
                             payload=encrypt_json_secret(payload), reason=reason, state=HELD, copies=1, attempts=0,
                             first_load_read_at=first_load_read_at, received_at=at, last_seen_at=at,
                             expires_at=at + keep_for())
        try:
            # A savepoint: a copy held at this very moment (the unique open fingerprint) undoes
            # only this insert, and the row it copies takes the count.
            async with db.begin_nested():
                db.add(row)
        except IntegrityError:
            if not await _add_to_copy(db, fingerprint, at):
                raise
            return 0
        record_audit(db, clinic_id=whose.clinic_id, entity_type=ENTITY, entity_id=row.id, action="held",
                     source="system", details={**_ids(whose), "source": source, "provider": provider,
                                               "reason": reason})
        return 1
    return 0


async def _add_to_copy(db, fingerprint: str, at: datetime) -> bool:
    added = await db.execute(update(QuarantinedRow).where(
        QuarantinedRow.fingerprint == fingerprint, QuarantinedRow.state.in_(OPEN))
        .values(copies=QuarantinedRow.copies + 1, last_seen_at=at).execution_options(synchronize_session=False))
    return bool(added.rowcount)


def _fingerprint(whose: Whose, source: str, payload: Any, first_load_read_at: datetime | None) -> str:
    said = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    load = as_utc(first_load_read_at).isoformat() if first_load_read_at else ""
    return hash_lookup(f"{whose.clinic_id}|{whose.dso_id}|{source}|{load}|{said}")


async def tell_team(db, whose: Whose) -> None:
    """Our team's alert for the rows held now (one per clinic, its message kept up to date). Never
    refuses a delivery already held: a failure here is logged, and the next one or the sweep
    tells again."""
    try:
        held, oldest_expiry = await _counts(db, whose)
        if not held:
            return
        clinic = await _alert_clinic(db, whose)
        message = (f"{held} row(s) {await _system(db, whose)} sent that FumiSync could not read are held for our "
                   f"team (tools.quarantine list {whose.tool_scope}). The first is removed unread on "
                   f"{oldest_expiry:%Y-%m-%d %H:%M} UTC unless it is replayed or dropped.")
        if clinic is None:
            logger.error("Rows FumiSync could not read are held for our team", extra={**_log(whose), "held": held})
            return
        await sync_alerts.raise_alert(db, clinic, audience=sync_alerts.INTERNAL, code=QUARANTINED,
                                      subject=whose.subject, message=message)
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Could not tell our team of the rows held", extra=_log(whose))


# ------------------------------------------------------------------ our team's tools

async def list_rows(db, whose: Whose, *, states=OPEN) -> list[QuarantinedRow]:
    return list((await db.scalars(select(QuarantinedRow).where(*whose.where(), QuarantinedRow.state.in_(states))
                                  .order_by(QuarantinedRow.received_at))).all())


async def show(db, row_id: UUID, whose: Whose, *, by: str) -> dict | None:
    """A held row for our team: why, how often, until when, and its shape. Recorded."""
    _named(by)
    row = await _row(db, row_id, whose)
    if row is None:
        return None
    payload = decode_json_secret(row.payload) if row.payload else None
    made_of = shape(payload) if payload is not None else None
    if payload is not None and row.source == MESSAGE:
        body = message_body(payload)
        try:
            made_of = shape(json.loads(body))
        except (ValueError, UnicodeDecodeError, RecursionError):
            made_of = f"not JSON ({len(body)} bytes)"
    record_audit(db, clinic_id=row.clinic_id, entity_type=ENTITY, entity_id=row.id, action="viewed", source="tools",
                 details={**_ids(Whose.of(row)), "by": by})
    await db.commit()
    return {"id": row.id, "state": row.state, "source": row.source, "provider": row.provider, "reason": row.reason,
            "copies": row.copies, "attempts": row.attempts, "received_at": row.received_at,
            "expires_at": row.expires_at, "escalated_at": row.escalated_at, "settled_at": row.settled_at,
            "shape": made_of}


async def replay(db, row_id: UUID, whose: Whose, *, by: str, note: str = "") -> str:
    """Send a held row through its intake again, once the reader is fixed. Returns what became of it:
    "replaying" (its changes are in the line; the sweep settles it once they went through),
    "recovered" (the intake said it needed nothing more: the CRM shows it already, another clinic's
    row, a write's answer settled; handled),
    "still unreadable", "not now: <why>", "superseded", "failed", "expired" (kept as long as
    allowed: the sweep removes it and tells our team), or "not held" (another replay has it, it is
    settled, or it is not whose it was said to be).

    A row past the time it is kept is never replayed, even before the sweep has removed it
    (review, 2026-12-16): the claim itself checks it, in the same statement."""
    _named(by)
    now = _now()
    claimed = await db.execute(update(QuarantinedRow).where(
        QuarantinedRow.id == row_id, QuarantinedRow.state == HELD, QuarantinedRow.expires_at > now, *whose.where())
        .values(state=REPLAYING, replayed_at=now, attempts=QuarantinedRow.attempts + 1, event_ids=None)
        .execution_options(synchronize_session=False))
    await db.commit()
    if not claimed.rowcount:
        overdue = await db.scalar(select(QuarantinedRow.id).where(
            QuarantinedRow.id == row_id, QuarantinedRow.state == HELD, QuarantinedRow.expires_at <= now,
            *whose.where()))
        await db.commit()
        return "expired" if overdue is not None else "not held"
    row = await db.get(QuarantinedRow, row_id, populate_existing=True)
    audit = {**_ids(whose), "by": by, "note": note}
    context = Replay(row_id=row.id, received_at=as_utc(row.received_at), replayed_at=now)
    try:
        await _through_the_intake(db, row, context)
    except StillUnreadable as exc:
        await db.rollback()
        reason = sanitize(exc.error)
        await _back_to_held(db, row_id, reason=reason)
        await _audit(db, row_id, whose, "replay_still_unreadable", {**audit, "reason": reason})
        return "still unreadable"
    except NotNow as exc:
        await db.rollback()
        await _back_to_held(db, row_id)
        await _audit(db, row_id, whose, "replay_not_now", {**audit, "why": str(exc)})
        return f"not now: {exc}"
    except Superseded as exc:
        await db.rollback()
        await _settle(db, row_id, DROPPED, whose, action="superseded", details={**audit, "why": str(exc)})
        return "superseded"
    except Exception as exc:
        await db.rollback()
        logger.exception("A held row could not be replayed", extra={**_log(whose), "row_id": str(row_id)})
        await _back_to_held(db, row_id)
        await _audit(db, row_id, whose, "replay_failed", {**audit, "error": type(exc).__name__})
        return "failed"
    if context.event_ids:
        await _audit(db, row_id, whose, "replayed", {**audit, "changes": len(context.event_ids)})
        return "replaying"
    if context.outcome is None:
        # Nothing in the line, and no word of why: kept, never removed on a guess.
        why = "the intake did not say what became of it"
        await _back_to_held(db, row_id)
        await _audit(db, row_id, whose, "replay_not_now", {**audit, "why": why})
        return f"not now: {why}"
    await _settle(db, row_id, RECOVERED, whose, action="recovered",
                  details={**audit, "outcome": context.outcome}, only_from=(REPLAYING,))
    return "recovered"


async def drop(db, row_id: UUID, whose: Whose, *, by: str, note: str) -> bool:
    """Our team decided a held row needs nothing (its change was made by hand, or it is noise)."""
    _named(by)
    if not note.strip():
        raise ValueError("Say why it is dropped (note)")
    return await _settle(db, row_id, DROPPED, whose, action="dropped", details={**_ids(whose), "by": by, "note": note},
                         only_from=(HELD,))


async def acknowledge_expired(db, whose: Whose, *, by: str, note: str = "") -> bool:
    """Our team looked at the rows removed unread: their alert closes."""
    _named(by)
    clinic = await _alert_clinic(db, whose)
    if clinic is None:
        return False
    alert = await sync_alerts.open_alert(db, clinic, QUARANTINE_EXPIRED, whose.subject)
    if alert is None:
        return False
    record_audit(db, clinic_id=whose.clinic_id, entity_type=ENTITY, entity_id=None, action="expired_acknowledged",
                 source="tools", details={**_ids(whose), "by": by, "note": note})
    await sync_alerts.resolve_alert(db, clinic, alert)
    return True


# ------------------------------------------------------------------ the sweep

async def sweep(db) -> dict:
    """Settle what is clear (the worker's sweep): replays whose changes went through, replays that
    died on the way, first-load rows a new load replaced; tell our team of rows about to go; remove
    rows kept as long as allowed; close the alerts of clinics with nothing held."""
    done = {"recovered": await _confirm_replays(db), "superseded": await _drop_replaced_loads(db),
            "escalated": await _escalate(db), "expired": await _expire(db)}
    await _close_quiet_alerts(db)
    await _tell_untold(db)
    return done


async def _confirm_replays(db) -> int:
    recovered = 0
    now = _now()
    for row in (await db.scalars(select(QuarantinedRow).where(QuarantinedRow.state == REPLAYING)
                                 .execution_options(populate_existing=True))).all():
        whose = Whose.of(row)
        if not row.event_ids:
            if row.replayed_at is None or now - as_utc(row.replayed_at) > CLAIM_FOR:
                await _back_to_held(db, row.id)
                await _audit(db, row.id, whose, "replay_abandoned", {**_ids(whose)})
            continue
        ids = [UUID(value) for value in row.event_ids]
        found = dict((await db.execute(select(InboundEvent.id, InboundEvent.processing_status)
                                       .where(InboundEvent.id.in_(ids)))).all())
        if len(found) < len(ids):
            # Its changes left the line before they went through (their clinic was removed): held again.
            await _back_to_held(db, row.id)
            await _audit(db, row.id, whose, "replay_lost", {**_ids(whose)})
        elif all(status in GONE_THROUGH for status in found.values()):
            if await _settle(db, row.id, RECOVERED, whose, action="recovered",
                             details={**_ids(whose), "outcome": "its changes went through the line"},
                             only_from=(REPLAYING,)):
                recovered += 1
    await db.commit()
    return recovered


async def _drop_replaced_loads(db) -> int:
    """A first load started again reads every appointment anew: the earlier load's rows are not needed."""
    dropped = 0
    rows = (await db.execute(select(QuarantinedRow.id, QuarantinedRow.clinic_id, QuarantinedRow.first_load_read_at,
                                    ClinicFirstLoad.read_at)
                             .outerjoin(ClinicFirstLoad, ClinicFirstLoad.clinic_id == QuarantinedRow.clinic_id)
                             .where(QuarantinedRow.source == FIRST_LOAD, QuarantinedRow.state == HELD))).all()
    for row_id, clinic_id, read_by, read_now in rows:
        if read_now is not None and read_by is not None and as_utc(read_now) == as_utc(read_by):
            continue
        if await _settle(db, row_id, DROPPED, Whose(clinic_id), action="superseded",
                         details={"clinic_id": str(clinic_id), "why": "the clinic's first load started again"},
                         only_from=(HELD,)):
            dropped += 1
    return dropped


async def _escalate(db) -> int:
    """Our team told of held rows about to be removed unread. Each mark is saved in the commit that
    saves its alert, or neither is, so the next sweep tells again (review, 2026-12-16: the mark was
    saved first, and an alert that then failed was never raised: the rows went unannounced)."""
    now = _now()
    # Held rows only: a replayed one's change is in the line already, and the line's own alerts
    # (the dead queue) tell our team if it cannot get through. A replay that died on the way is
    # held again by then (_confirm_replays), and told of here.
    rows = (await db.execute(select(QuarantinedRow.id, QuarantinedRow.clinic_id, QuarantinedRow.dso_id,
                                    QuarantinedRow.expires_at).where(
        QuarantinedRow.state == HELD, QuarantinedRow.escalated_at.is_(None),
        QuarantinedRow.expires_at <= now + escalate_before()))).all()
    escalated = 0
    for whose, group in _by_whose(rows).items():
        try:
            marked = []
            for row in group:
                done = await db.execute(update(QuarantinedRow).where(
                    QuarantinedRow.id == row.id, QuarantinedRow.state == HELD, QuarantinedRow.escalated_at.is_(None))
                    .values(escalated_at=now).execution_options(synchronize_session=False))
                if done.rowcount:
                    record_audit(db, clinic_id=whose.clinic_id, entity_type=ENTITY, entity_id=row.id,
                                 action="escalated", source="system",
                                 details={**_ids(whose), "expires_at": as_utc(row.expires_at).isoformat()})
                    marked.append(row)
            announce = None
            if marked:
                first = min(as_utc(row.expires_at) for row in marked)
                announce = await _note_incident(
                    db, whose, QUARANTINE_EXPIRING,
                    f"{len(marked)} held row(s) {await _system(db, whose)} sent are removed unread from "
                    f"{first:%Y-%m-%d %H:%M} UTC: fix the reader and replay them, or drop them "
                    f"(tools.quarantine list {whose.tool_scope}).")
            await db.commit()
        except SQLAlchemyError:
            await db.rollback()
            logger.exception("Could not tell our team of held rows about to be removed", extra=_log(whose))
            continue
        escalated += len(marked)
        if announce is not None:
            await announce()
    return escalated


async def _expire(db) -> int:
    """Rows kept as long as allowed are removed. A held row goes unread, and our team is told in
    the commit that removes it (as _escalate). A replayed row goes as handed over only once the
    line's changes it made are found saved (review, 2026-12-16: a replay that stopped after its
    claim, before its change reached the line, was removed as handed over, and nobody was told)."""
    now = _now()
    rows = (await db.execute(select(QuarantinedRow.id, QuarantinedRow.clinic_id, QuarantinedRow.dso_id,
                                    QuarantinedRow.state, QuarantinedRow.event_ids, QuarantinedRow.replayed_at).where(
        QuarantinedRow.state.in_(OPEN), QuarantinedRow.expires_at <= now))).all()
    removed = 0
    for whose, group in _by_whose(rows).items():
        try:
            gone = unread = 0
            for row in group:
                handed_over = row.state == REPLAYING and await _in_the_line(db, row.event_ids)
                if row.state == REPLAYING and not handed_over and row.replayed_at is not None \
                        and now - as_utc(row.replayed_at) <= CLAIM_FOR:
                    continue  # a replay running now: its change may be about to reach the line
                if await _settle(db, row.id, EXPIRED, whose, action="expired",
                                 details={**_ids(whose), "kept_days": settings.quarantine_keep_days,
                                          "unread": not handed_over},
                                 only_from=(row.state,), commit=False):
                    gone += 1
                    unread += not handed_over
            announce = None
            if unread:
                announce = await _note_incident(
                    db, whose, QUARANTINE_EXPIRED,
                    f"{unread} row(s) {await _system(db, whose)} sent that FumiSync could not read were removed "
                    f"unread after {settings.quarantine_keep_days} days: the changes they held never reached the "
                    f"CRM. tools.quarantine list {whose.tool_scope} --state expired lists them; acknowledge "
                    "closes this alert.")
            await db.commit()
        except SQLAlchemyError:
            await db.rollback()
            logger.exception("Could not remove the held rows kept as long as allowed", extra=_log(whose))
            continue
        removed += gone
        if unread:
            logger.error("Rows FumiSync could not read were removed unread", extra={**_log(whose), "rows": unread})
        if announce is not None:
            await announce()
    return removed


async def _in_the_line(db, event_ids) -> bool:
    """Whether every change a replay put in the line is saved there: the durable proof its row was
    handed over. None noted, or one missing: not handed over."""
    if not event_ids:
        return False
    ids = {UUID(value) for value in event_ids}
    found = await db.scalar(select(func.count()).select_from(InboundEvent).where(InboundEvent.id.in_(ids)))
    return found == len(ids)


async def _tell_untold(db) -> None:
    """A clinic's or DSO's rows held with no alert open for them: told again. The alert raised when
    they were held can fail after the rows were saved (tell_team never refuses a delivery already
    held), and would otherwise only be raised by the next row held. Nobody's rows have no alert to
    look for: the log told our team when they were held."""
    held = (await db.execute(select(QuarantinedRow.clinic_id, QuarantinedRow.dso_id).where(
        QuarantinedRow.state.in_(OPEN)).where(
        (QuarantinedRow.clinic_id.is_not(None)) | (QuarantinedRow.dso_id.is_not(None))).distinct())).all()
    for clinic_id, dso_id in held:
        whose = Whose(clinic_id, dso_id)
        clinic = await _alert_clinic(db, whose)
        if clinic is not None and await sync_alerts.open_alert(db, clinic, QUARANTINED, whose.subject) is None:
            await tell_team(db, whose)
    await db.commit()


async def _close_quiet_alerts(db) -> None:
    """A clinic's alerts of held rows close once nothing of whose they are is held."""
    alerts = (await db.scalars(select(SyncAlert).where(
        SyncAlert.code.in_((QUARANTINED, QUARANTINE_EXPIRING)), SyncAlert.resolved_at.is_(None)))).all()
    for alert in alerts:
        whose = _whose_alert(alert)
        if whose is not None and not (await _counts(db, whose))[0]:
            clinic = await db.get(RegisteredClinics, alert.clinic_id)
            if clinic is not None:
                await sync_alerts.resolve_alert(db, clinic, alert)


# ------------------------------------------------------------------ helpers

async def _through_the_intake(db, row: QuarantinedRow, context: Replay) -> None:
    """The intake the row came through, as if it came again."""
    payload = decode_json_secret(row.payload)
    if row.source == MESSAGE:
        from app.services import installed_webhooks
        await installed_webhooks.route(db, message_body(payload), replay=context)
        return
    if row.source == FIRST_LOAD:
        from app.services import first_load
        await first_load.replay_row(db, row.clinic_id, payload, read_at=row.first_load_read_at, replay=context)
        return
    from app.integrations.practice.registry import practice_events_for, practice_provider
    from app.services.practice_webhook_service import accept_practice_changes, accept_shared_practice_changes
    if row.dso_id is not None:
        feed = await db.scalar(select(DsoPracticeFeed).where(DsoPracticeFeed.dso_id == row.dso_id).limit(1))
        reader = practice_events_for(feed.provider) if feed is not None else None
        if feed is None or reader is None or feed.provider != row.provider:
            raise NotNow("the DSO's shared database is not the one that sent it any more")
        await accept_shared_practice_changes(db, feed, events=[payload], reader=reader, replay=context)
        return
    clinic = await db.get(RegisteredClinics, row.clinic_id, populate_existing=True)
    provider = practice_provider(clinic)
    reader = practice_events_for(provider)
    if reader is None or provider != row.provider:
        raise NotNow("the clinic's dental system is not the one that sent it any more")
    await accept_practice_changes(db, clinic, events=[payload], reader=reader, replay=context)


async def _back_to_held(db, row_id: UUID, *, reason: str | None = None) -> None:
    values = {"state": HELD, "event_ids": None}
    if reason is not None:
        values["reason"] = reason
    await db.execute(update(QuarantinedRow).where(QuarantinedRow.id == row_id, QuarantinedRow.state == REPLAYING)
                     .values(**values).execution_options(synchronize_session=False))
    await db.commit()


async def _settle(db, row_id: UUID, state: str, whose: Whose, *, action: str, details: dict,
                  only_from=OPEN, commit: bool = True) -> bool:
    """Settled: nothing of the row is kept. Recorded. False when it was not in a state to be."""
    settled = await db.execute(update(QuarantinedRow).where(
        QuarantinedRow.id == row_id, QuarantinedRow.state.in_(only_from), *whose.where())
        .values(state=state, payload=None, settled_at=_now()).execution_options(synchronize_session=False))
    if not settled.rowcount:
        if commit:
            await db.commit()
        return False
    record_audit(db, clinic_id=whose.clinic_id, entity_type=ENTITY, entity_id=row_id, action=action,
                 source="tools" if "by" in details else "system", details=details)
    if commit:
        await db.commit()
        if state != EXPIRED:
            await _close_if_quiet(db, whose)
    return True


async def _audit(db, row_id: UUID, whose: Whose, action: str, details: dict) -> None:
    record_audit(db, clinic_id=whose.clinic_id, entity_type=ENTITY, entity_id=row_id, action=action,
                 source="tools" if "by" in details else "system", details=details)
    await db.commit()


async def _close_if_quiet(db, whose: Whose) -> None:
    if (await _counts(db, whose))[0]:
        return
    clinic = await _alert_clinic(db, whose)
    if clinic is None:
        return
    for code in (QUARANTINED, QUARANTINE_EXPIRING):
        alert = await sync_alerts.open_alert(db, clinic, code, whose.subject)
        if alert is not None:
            await sync_alerts.resolve_alert(db, clinic, alert)


async def _note_incident(db, whose: Whose, code: str, message: str):
    """Our team's alert, in the caller's transaction (sync_alerts.note_internal): saved with what it
    reports. Returns what to call after the commit (None: nothing). Nobody's rows have no clinic to keep an alert
    under: the log tells our team, now, before the commit, so a commit that fails tells again on
    the next sweep rather than never."""
    clinic = await _alert_clinic(db, whose)
    if clinic is None:
        logger.error(message, extra=_log(whose))
        return None
    return await sync_alerts.note_internal(db, clinic, code=code, subject=whose.subject, message=message)


def _by_whose(rows) -> dict[Whose, list]:
    grouped: dict[Whose, list] = {}
    for row in rows:
        grouped.setdefault(Whose(row.clinic_id, row.dso_id), []).append(row)
    return grouped


async def _counts(db, whose: Whose) -> tuple[int, datetime | None]:
    held, first_expiry = (await db.execute(select(func.count(), func.min(QuarantinedRow.expires_at)).where(
        *whose.where(), QuarantinedRow.state.in_(OPEN)))).one()
    return held, as_utc(first_expiry) if first_expiry is not None else None


async def _alert_clinic(db, whose: Whose) -> RegisteredClinics | None:
    """The clinic an internal alert is kept under: the row's clinic, or the clinic whose keys set the
    DSO's shared sending up. Nobody's rows have none: the worker's log tells our team."""
    if whose.clinic_id is not None:
        return await db.get(RegisteredClinics, whose.clinic_id)
    if whose.dso_id is not None:
        sender = await db.scalar(select(DsoPracticeFeed.sender_clinic_id).where(
            DsoPracticeFeed.dso_id == whose.dso_id).limit(1))
        return await db.get(RegisteredClinics, sender) if sender is not None else None
    return None


def _whose_alert(alert: SyncAlert) -> Whose | None:
    if alert.subject_key == "clinic":
        return Whose(alert.clinic_id)
    if alert.subject_key.startswith("dso:"):
        try:
            return Whose(dso_id=UUID(alert.subject_key[4:]))
        except ValueError:
            return None
    return None


async def _system(db, whose: Whose) -> str:
    """The dental system, as our team knows it."""
    provider = await db.scalar(select(QuarantinedRow.provider).where(*whose.where())
                               .order_by(QuarantinedRow.received_at.desc()).limit(1))
    return provider or "a dental system"


async def _row(db, row_id: UUID, whose: Whose) -> QuarantinedRow | None:
    return await db.scalar(select(QuarantinedRow).where(QuarantinedRow.id == row_id, *whose.where())
                           .execution_options(populate_existing=True))


def _named(by: str) -> None:
    if not (by or "").strip():
        raise ValueError("Say who is doing it (by)")


def _ids(whose: Whose) -> dict:
    return {key: str(value) for key, value in (("clinic_id", whose.clinic_id), ("dso_id", whose.dso_id))
            if value is not None}


def _log(whose: Whose) -> dict:
    return _ids(whose) or {"whose": "no practice of ours"}
