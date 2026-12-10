"""A wallet's address on FumiSync (owner, 2026-12-10): FSW-XXXX-XXXX-XXXX, unique to the wallet.

FumiSync issues it with the wallet. It names the wallet a transfer goes to, so a wallet's name
need not be unique. It is never shaped like a blockchain address (0x...): someone could send real
tokens to one on chain, and nobody holds it, so that money would be lost.

The characters are Crockford's base32: digits and capitals without I, L, O and U, so none reads
as another, and O, I and L typed by mistake are read as 0, 1 and 1. Eleven are random (55 bits:
two wallets drawing the same one is about one chance in tens of quadrillions, and the database's
unique index refuses it anyway). The twelfth checks the others (Luhn mod 32, as a card number's
last digit does), so any one mistyped character is caught before money moves.
"""
from __future__ import annotations

import secrets
from typing import Any

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PREFIX = "FSW"
RANDOM_LENGTH = 11
LENGTH = len("FSW-XXXX-XXXX-XXXX")
_READ_AS = str.maketrans({"O": "0", "I": "1", "L": "1"})


def _luhn_total(characters: str, *, doubled_first: bool) -> int:
    """Luhn mod 32 from the right: every other character doubled, its two base-32 digits added."""
    total, double = 0, doubled_first
    for character in reversed(characters):
        addend = ALPHABET.index(character) * (2 if double else 1)
        total += addend // len(ALPHABET) + addend % len(ALPHABET)
        double = not double
    return total


def check_character(body: str) -> str:
    """The character that makes body's Luhn mod 32 total come out even."""
    return ALPHABET[-_luhn_total(body, doubled_first=True) % len(ALPHABET)]


def _format(characters: str) -> str:
    return f"{PREFIX}-{characters[0:4]}-{characters[4:8]}-{characters[8:12]}"


def new_address() -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(RANDOM_LENGTH))
    return _format(body + check_character(body))


def normalize_address(text: Any) -> str | None:
    """An address as typed or pasted (any capitals, spaces or dashes), written the one way it is
    kept; None when it is not a FumiSync wallet address, or a character in it is mistyped."""
    if not isinstance(text, str):
        return None
    compact = "".join(text.split()).replace("-", "").upper().translate(_READ_AS)
    if len(compact) != len(PREFIX) + RANDOM_LENGTH + 1 or not compact.startswith(PREFIX):
        return None
    characters = compact[len(PREFIX):]
    if any(character not in ALPHABET for character in characters):
        return None
    if _luhn_total(characters, doubled_first=False) % len(ALPHABET):
        return None
    return _format(characters)
