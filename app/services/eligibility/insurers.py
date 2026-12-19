"""Which insurer each carrier in a clinic's dental system is (app.domain.insurers), looked up once.

    insurer = await insurers.placed(db, clinic_id, carrier)

The clinic's row for the carrier (clinic_insurers) is returned as it is when it was already
looked up. The clearinghouse is searched, and the row written, only when:
- the carrier is new to the clinic;
- its name or electronic id in the dental system differs from what the row was looked up with
  (the clinic's team corrected it: what was decided before was about another spelling or id);
  capitals, spacing and punctuation aside, as the matching rule reads them;
- it could not be placed, and was last looked at more than LOOK_AGAIN_AFTER ago (the
  clearinghouse adds insurers every day).

A matched row is kept as it is while the carrier is as it was: the clearinghouse keeps an insurer's
old ids working, and a person's choice is theirs. Nothing is committed here: the row is saved with the caller's own work. A
failure to reach the clearinghouse is raised as it came (app.domain.errors): the caller decides
whether to wait.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.domain import insurers as rule
from app.domain.insurers import Carrier, Match, Payer
from app.integrations.eligibility.registry import payer_directory
from app.integrations.practice.ports import InsuranceCarrier
from app.models.entities import ClinicInsurer

LOOK_AGAIN_AFTER = timedelta(hours=24)


async def known(db, clinic_id: UUID, carrier_id: int | str) -> ClinicInsurer | None:
    """The clinic's row for this carrier, if it was ever looked up."""
    return await db.scalar(select(ClinicInsurer).where(ClinicInsurer.clinic_id == clinic_id,
                                                       ClinicInsurer.carrier_ref == str(carrier_id)))


def settled(row: ClinicInsurer | None, *, name: str, now: datetime, waiting: bool = False) -> bool:
    """Whether the row can be used without reading the carrier again from the dental system: it
    is matched under this name, or was looked at too recently to look again.

    waiting: a person asked for this check. They may have just corrected the carrier in the dental
    system (its electronic id is not on the patient's plan, so only reading the carrier shows it),
    and "Check again" has to see the correction: the carrier is always read again for them."""
    if waiting or row is None or rule.same_name(row.carrier_name) != rule.same_name(name):
        return False
    return row.state == rule.MATCHED or _aware(row.looked_at) > now - LOOK_AGAIN_AFTER


async def placed(db, clinic_id: UUID, carrier: InsuranceCarrier, *, now: datetime | None = None,
                 waiting: bool = False) -> ClinicInsurer:
    """The clinic's row for this carrier, looked up at the clearinghouse when it has to be (above).
    waiting: a person is waiting on a page, so the search is tried once, briefly."""
    now = now or datetime.now(timezone.utc)
    row = await known(db, clinic_id, carrier.carrier_id)
    same = row is not None and _as_matched(row.carrier_name, row.carrier_payer_id) == _as_matched(carrier.name,
                                                                                                    carrier.payer_id)
    if same and (row.state == rule.MATCHED or _aware(row.looked_at) > now - LOOK_AGAIN_AFTER):
        return row
    found = await looked_up(Carrier(name=carrier.name, payer_id=carrier.payer_id), waiting=waiting)
    if row is None:
        row = await _added(db, clinic_id, carrier)
    _write(row, carrier, found, now)
    await db.flush()
    return row


async def look_again(db, row: ClinicInsurer, *, now: datetime | None = None) -> ClinicInsurer:
    """Search the clearinghouse again for a carrier already placed: it refused a question that
    named the insurer the row holds (its id for that insurer changed, or it no longer carries
    checks to it), so what was decided before cannot be trusted. A person's own choice is kept:
    only they can make another."""
    if row.matched_by == rule.BY_PERSON:
        return row
    carrier = InsuranceCarrier(carrier_id=row.carrier_ref, name=row.carrier_name, payer_id=row.carrier_payer_id)
    found = await looked_up(Carrier(name=carrier.name, payer_id=carrier.payer_id))
    _write(row, carrier, found, now or datetime.now(timezone.utc))
    await db.flush()
    return row


def chosen(row: ClinicInsurer, payer: Payer, *, by: UUID, now: datetime) -> None:
    """A person said which insurer this carrier is. Theirs stands from now on: it is not searched
    again while the carrier keeps its name and id in the dental system (placed, look_again)."""
    row.state, row.matched_by, row.chosen_by, row.looked_at = rule.MATCHED, rule.BY_PERSON, by, now
    row.payer_ref, row.payer_id, row.payer_name, row.payer_checks = payer.ref, payer.payer_id, payer.name, payer.checks
    row.offered = None


async def looked_up(carrier: Carrier, *, waiting: bool = False) -> Match:
    """Which of the clearinghouse's insurers the carrier is, searched now: by its electronic id
    when it has one, and by its name. Nothing is read from or written to FumiSync's database."""
    directory = payer_directory()
    by_id = await directory.find_payers(carrier.payer_id, waiting=waiting) if carrier.payer_id.strip() else []
    by_name = await directory.find_payers(carrier.name, waiting=waiting) if carrier.name.strip() else []
    return rule.match(carrier, by_id=by_id, by_name=by_name)


async def _added(db, clinic_id: UUID, carrier: InsuranceCarrier) -> ClinicInsurer:
    """A new row, or the one another run added in the meantime (a clinic's carrier has one row)."""
    row = ClinicInsurer(clinic_id=clinic_id, carrier_ref=str(carrier.carrier_id), carrier_name=carrier.name,
                        carrier_payer_id=carrier.payer_id, state=rule.NOT_FOUND, looked_at=datetime.now(timezone.utc))
    try:
        async with db.begin_nested():
            db.add(row)
    except IntegrityError:
        row = await known(db, clinic_id, carrier.carrier_id)
        if row is None:
            raise
    return row


def _write(row: ClinicInsurer, carrier: InsuranceCarrier, found: Match, now: datetime) -> None:
    payer = found.payer
    row.carrier_name, row.carrier_payer_id = carrier.name, carrier.payer_id
    row.state, row.matched_by, row.chosen_by, row.looked_at = found.state, found.by or None, None, now
    row.payer_ref = payer.ref if payer else None
    row.payer_id = payer.payer_id if payer else None
    row.payer_name = payer.name if payer else None
    row.payer_checks = payer.checks if payer else None
    row.offered = [_offer(offered) for offered in found.offered] or None


def _as_matched(name: str, payer_id: str) -> tuple[str, str]:
    """A carrier as the matching rule reads it: a change of capitals, spacing or punctuation alone
    cannot change which insurer it is, so it is no reason to search again."""
    return rule.same_name(name), rule.same_id(payer_id)


def _offer(payer: Payer) -> dict[str, str]:
    return {"ref": payer.ref, "payer_id": payer.payer_id, "name": payer.name, "checks": payer.checks}


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
