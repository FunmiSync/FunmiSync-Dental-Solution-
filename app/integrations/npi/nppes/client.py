"""The national NPI registry's public API (NPPES, run by CMS).

    GET https://npiregistry.cms.hhs.gov/api/?version=2.1&number=<10 digits>

- Public: no key, no account. Only an NPI is sent, which is public itself; never a patient.
- It answers 200 for everything it understood (read 2026-12-17, from its real answers):
  a record ({"result_count": 1, "results": [...]}), no such number ({"result_count": 0,
  "results": []}), and a number it refuses ({"Errors": [{"description": "NPI must be 10 digits",
  "field": "number", "number": "06"}]}). The last is raised as a refusal here.
"""
from __future__ import annotations

from typing import Any

from app.config import settings
from app.domain.errors import IntegrationError, ProviderUnavailable, RequestRefused, UnexpectedAnswer
from app.domain.operations import RequestNotSent
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.http_client import ProviderErrors, call_provider

API_VERSION = "2.1"


class NppesUnavailableError(ProviderUnavailable):
    pass


class NppesNotReachedError(NppesUnavailableError, RequestNotSent):
    """No connection could be opened: nothing was sent."""


class NppesRequestError(RequestRefused):
    """The registry refused the number as it was sent."""


ERRORS = ProviderErrors(name="The national NPI registry", unavailable=NppesUnavailableError,
                        not_reached=NppesNotReachedError, refused=NppesRequestError,
                        refused_hint="the number was not one it takes")
# One registry for everyone: an outage there is everyone's, so one breaker.
_BREAKER = CircuitBreaker(max_failures=5, reset_timeout=30, half_open_max_calls=1, name="nppes")


async def lookup(npi: str, *, waiting: bool = False) -> Any:
    """The registry's answer for one number, as it came. waiting: a person is waiting on a page,
    so one try and a short wait; else the usual tries of a background read."""
    try:
        answer = await call_provider(method="GET", url=settings.npi_registry_url, headers={}, breaker=_BREAKER,
                                     errors=ERRORS, params={"version": API_VERSION, "number": npi},
                                     timeout=8.0 if waiting else 15.0, read_tries=1 if waiting else 3)
    except IntegrationError:
        raise
    except ValueError as unread:  # a 200 whose body is not JSON (a proxy's page, a maintenance notice)
        raise UnexpectedAnswer("The national NPI registry answered with something other than JSON") from unread
    if isinstance(answer, dict) and answer.get("Errors"):
        raise NppesRequestError("The national NPI registry rejected the request; the number was not one it takes")
    return answer
