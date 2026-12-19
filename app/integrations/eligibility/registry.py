"""Which clearinghouse carries FumiSync's eligibility checks.

One for every clinic, on FumiSync's own account (owner, 2026-12-15): a clinic has no account or
key of its own, and each question names the clinic by its NPI. Changing clearinghouse means
writing its adapter and returning it here; nothing else in the core changes.
"""
from app.integrations.eligibility.ports import EligibilitySource, PayerDirectory
from app.integrations.eligibility.stedi.adapter import StediEligibility

_SOURCE = StediEligibility()


def eligibility_source() -> EligibilitySource:
    return _SOURCE


def payer_directory() -> PayerDirectory:
    """The clearinghouse's list of the insurers it reaches."""
    return _SOURCE
