"""The national registry's answer, turned into the core's record of an NPI (app.domain.npi).

What is read from a record (its field names, from real answers read 2026-12-17):
- number, and enumeration_type: "NPI-2" for a practice, "NPI-1" for one dentist.
- basic.organization_name for a practice; basic.first_name, last_name and credential for a
  dentist. basic.status: "A" is active; anything else is taken as not active.
- taxonomies[]: what it is registered as; the one marked primary is shown.
- addresses[]: the one whose address_purpose is LOCATION (where it practises), else the first.

A record for another number than the one asked for, or one with no name, cannot be read:
UnexpectedAnswer, never "no such NPI" and never a guess.
"""
from __future__ import annotations

from typing import Any

from app.domain.errors import UnexpectedAnswer
from app.domain.npi import INDIVIDUAL, ORGANISATION, Registered
from app.integrations.npi.nppes import client

KINDS = {"NPI-1": INDIVIDUAL, "NPI-2": ORGANISATION}
ACTIVE = "A"
# The registry prints "--" for a part of a name that was left empty.
EMPTY = {"", "--"}


class NppesRegistry:
    name = "nppes"

    async def find(self, npi: str, *, waiting: bool = False) -> Registered | None:
        return read_answer(await client.lookup(npi.strip(), waiting=waiting), npi.strip())


def read_answer(answer: Any, npi: str) -> Registered | None:
    if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
        raise UnexpectedAnswer("The national NPI registry's answer could not be read")
    records = answer["results"]
    if not records:
        return None
    record = records[0]
    basic = record.get("basic") if isinstance(record, dict) else None
    if not isinstance(basic, dict) or str(record.get("number") or "").strip() != npi:
        raise UnexpectedAnswer("The national NPI registry's answer could not be read")
    kind = KINDS.get(_text(record.get("enumeration_type")))
    name = _text(basic.get("organization_name")) if kind == ORGANISATION else _person(basic)
    if kind is None or not name:
        raise UnexpectedAnswer("The national NPI registry's answer could not be read")
    return Registered(npi=npi, name=name, kind=kind, active=_text(basic.get("status")).upper() == ACTIVE,
                      speciality=_speciality(record.get("taxonomies")), address=_address(record.get("addresses")))


def _person(basic: dict) -> str:
    name = " ".join(part for part in (_text(basic.get("first_name")), _text(basic.get("last_name"))) if part)
    credential = _text(basic.get("credential"))
    return f"{name}, {credential}" if name and credential else name


def _speciality(taxonomies: Any) -> str:
    listed = [item for item in taxonomies if isinstance(item, dict)] if isinstance(taxonomies, list) else []
    first = next((item for item in listed if item.get("primary") is True), listed[0] if listed else {})
    return _text(first.get("desc"))


def _address(addresses: Any) -> str:
    listed = [item for item in addresses if isinstance(item, dict)] if isinstance(addresses, list) else []
    place = next((item for item in listed if _text(item.get("address_purpose")).upper() == "LOCATION"),
                 listed[0] if listed else {})
    street = " ".join(part for part in (_text(place.get("address_1")), _text(place.get("address_2"))) if part)
    return ", ".join(part for part in (street, _text(place.get("city")), _text(place.get("state"))) if part)


def _text(value: Any) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return "" if text in EMPTY else text
