"""A clinic's NPI, and what the national registry says of it.

The NPI (National Provider Identifier) is the 10-digit number US insurers know a practice or a
dentist by. Every eligibility question is asked under the clinic's: an insurer answers only a
practice it knows, and reads the practice's name from the national registry, not from FumiSync.

- is_npi: whether ten digits can be an NPI at all (its last digit checks the other nine), so a
  slip of the finger is caught before anything is asked.
- Registered: the registry's public record of one NPI, shown to the clinic's admin before they
  allow checks under it: "is this your clinic?".
"""
from dataclasses import dataclass

# Who a number was given to: a practice (a company, a group), or one dentist in their own name.
ORGANISATION, INDIVIDUAL = "organisation", "individual"


@dataclass(frozen=True)
class Registered:
    """The national registry's record of one NPI. Public: no patient is named in it."""
    npi: str
    name: str             # the practice's legal name, or the dentist's own
    kind: str             # ORGANISATION or INDIVIDUAL
    active: bool = True   # False: the registry has it as deactivated, and insurers refuse it
    speciality: str = ""  # what it is registered as first ("Dentist, General Practice")
    address: str = ""     # where it practises, on one line


def is_npi(value: str) -> bool:
    """Ten digits whose last is the check digit (the Luhn sum over 80840 + the first nine)."""
    npi = value.strip()
    if len(npi) != 10 or not npi.isascii() or not npi.isdigit():
        return False
    total = 0
    for index, character in enumerate(reversed("80840" + npi)):
        digit = int(character)
        if index % 2 == 1:
            digit = digit * 2 - 9 if digit > 4 else digit * 2
        total += digit
    return total % 10 == 0
