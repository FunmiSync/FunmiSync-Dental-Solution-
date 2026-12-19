"""What the core needs from the national NPI registry, in the core's words.

The registry is the public list of every NPI and who holds it. FumiSync reads one record from it
when a clinic's admin types the clinic's NPI, so they see the name insurers will see before they
allow checks under it (app.domain.npi.Registered). No patient is ever named to it.

Failures are raised as the shared kinds in app.domain.errors:
- ProviderUnavailable: the registry did not answer this time; worth asking again.
- RequestRefused: the registry refused the number as it was sent.
- UnexpectedAnswer: a reply the adapter cannot read. Never read as "no such NPI".

A number the registry does not hold is not a failure: find() returns None.
"""
from typing import Protocol, runtime_checkable

from app.domain.npi import Registered


@runtime_checkable
class NpiRegistry(Protocol):
    name: str

    async def find(self, npi: str, *, waiting: bool = False) -> Registered | None:
        """The registry's record of this NPI; None when it holds none. waiting: a person is
        waiting on a page, so it is tried once, briefly."""
        ...
