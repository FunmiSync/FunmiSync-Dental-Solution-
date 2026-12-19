"""Which insurer a clinic's dental system means, as the clearinghouse knows it.

A dental system keeps each insurer the clinic's own way: a name staff typed ("Delta Dental of
CA") and, when they entered one, the electronic id their claims go by. An eligibility question
must name the insurer by the clearinghouse's id. match() decides which of the clearinghouse's
insurers a clinic's carrier is, from what its search returned.

The clearinghouse's search is loose: a name it has never heard of still returns its nearest
hundred. So nothing is taken from the search's order or score. A carrier is matched only when:

1. its electronic id is exactly one of an insurer's ids (insurers keep their old ids as aliases),
   and only one dental insurer has it; when several do, the one that goes by the carrier's name; or
2. its name is exactly one dental insurer's name or one of its other names, letter for letter once
   case, punctuation and spacing are put aside. When several go by it, the one whose own name it
   is: a smaller company may list a larger one's name among its other names ("Cigna" is one of
   Loyal American's), and a clinic that typed "Cigna" means Cigna.

Anything else is for a person to choose: a wrong guess would send a paid question to the wrong
company, and the clinic's team would be told its patient cannot be found. The nearest few are
kept to choose from.
"""
from dataclasses import dataclass

# Whether the clearinghouse can carry eligibility checks to an insurer.
CHECKS_SUPPORTED, CHECKS_NEED_ENROLMENT, CHECKS_NOT_SUPPORTED = "supported", "needs_enrolment", "not_supported"
# How a carrier was matched, and by whom.
BY_ID, BY_NAME, BY_PERSON = "id", "name", "person"
# What came of looking.
MATCHED, TO_CHOOSE, NOT_FOUND = "matched", "to_choose", "not_found"
OFFERED = 5  # how many of the nearest are kept for a person to choose from


@dataclass(frozen=True)
class Carrier:
    """An insurer as a clinic's dental system has it."""
    name: str
    payer_id: str = ""  # its electronic id there; "" when the clinic entered none


@dataclass(frozen=True)
class Payer:
    """An insurer as the clearinghouse knows it."""
    ref: str                       # the clearinghouse's own reference, which never changes
    payer_id: str                  # the id a question names it by
    name: str
    ids: frozenset[str] = frozenset()    # every id it goes by, old ones included
    names: frozenset[str] = frozenset()  # every other name it goes by
    dental: bool = True            # it has dental plans
    checks: str = CHECKS_SUPPORTED


@dataclass(frozen=True)
class Match:
    state: str                         # MATCHED, TO_CHOOSE or NOT_FOUND
    payer: Payer | None = None         # the one matched
    by: str = ""                       # BY_ID or BY_NAME
    offered: tuple[Payer, ...] = ()    # for a person to choose from, nearest first


def match(carrier: Carrier, *, by_id: list[Payer], by_name: list[Payer]) -> Match:
    """by_id: what the clearinghouse's search returned for the carrier's electronic id ([] when it
    has none); by_name: what it returned for the carrier's name. Both nearest first."""
    wanted_id, wanted_name = same_id(carrier.payer_id), same_name(carrier.name)
    dental_by_id, dental_by_name = _dental(by_id), _dental(by_name)
    if wanted_id:
        with_id = [payer for payer in dental_by_id if wanted_id in _ids(payer)]
        meant = _meant(with_id, wanted_name)
        if meant is not None:
            return Match(MATCHED, meant, BY_ID)
        if with_id:
            return Match(TO_CHOOSE, offered=tuple(with_id[:OFFERED]))
    if wanted_name:
        with_name = [payer for payer in dental_by_name if wanted_name in _names(payer)]
        meant = _meant(with_name, wanted_name)
        if meant is not None:
            return Match(MATCHED, meant, BY_NAME)
        if with_name:
            return Match(TO_CHOOSE, offered=tuple(with_name[:OFFERED]))
    nearest = _unique(dental_by_id + dental_by_name)[:OFFERED]
    return Match(TO_CHOOSE if nearest else NOT_FOUND, offered=tuple(nearest))


def same_id(value: str) -> str:
    """An insurer's id as compared: case and surrounding space put aside, nothing else. A leading
    zero is part of the id."""
    return value.strip().upper()


def same_name(value: str) -> str:
    """A name as compared: its letters and digits only, in one case, "&" read as "and"."""
    return "".join(character for character in value.casefold().replace("&", " and ") if character.isalnum())


def _meant(fitting: list[Payer], wanted_name: str) -> Payer | None:
    """The one insurer meant, among those the id or the name fits: the only one; else the only
    one that goes by the carrier's name; else the only one whose own name it is. None when that
    still leaves several, or none."""
    if len(fitting) == 1:
        return fitting[0]
    if not wanted_name:
        return None
    for names_of in (_names, lambda payer: {same_name(payer.name)}):
        narrowed = [payer for payer in fitting if wanted_name in names_of(payer)]
        if len(narrowed) == 1:
            return narrowed[0]
    return None


def _dental(payers: list[Payer]) -> list[Payer]:
    return [payer for payer in payers if payer.dental]


def _ids(payer: Payer) -> set[str]:
    return {same_id(value) for value in (payer.payer_id, *payer.ids)} - {""}


def _names(payer: Payer) -> set[str]:
    return {same_name(value) for value in (payer.name, *payer.names)} - {""}


def _unique(payers: list[Payer]) -> list[Payer]:
    seen, kept = set(), []
    for payer in payers:
        if payer.ref not in seen:
            seen.add(payer.ref)
            kept.append(payer)
    return kept
