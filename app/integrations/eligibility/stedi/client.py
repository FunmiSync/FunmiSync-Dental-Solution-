"""Stedi's real-time eligibility check (https://www.stedi.com/docs/healthcare/api-reference/post-eligibility-check).

    POST https://healthcare.us.stedi.com/2026-06-01/eligibility-check
    Authorization: <api key>

- One key for FumiSync (settings.stedi_api_key), for every clinic (owner, 2026-12-15). A test key
  takes only Stedi's mock patients and costs nothing; a production key reaches real insurers and
  is billed per answer.
- Stedi answers 200 whenever an insurer was asked, even when the insurer rejected the question:
  its rejections are in the body (errors[]), and are for the adapter to read. A 400 is Stedi
  refusing the question before any insurer saw it: FumiSync's own to fix, never asked again as
  it is. Stedi not knowing the insurer's id, or not carrying its checks, is one of those (a
  message saying the payer "is not configured", or the insurers' reject code 79 in the body).
  A 429 means too many of FumiSync's checks are open at once: nothing was asked.
- A question is sent once. Stedi itself asks the insurer again for up to two minutes while the
  request is open (ports.ANSWER_WITHIN waits that long).
- Nothing of a request or an answer is ever logged: both carry a name, a date of birth and a
  member ID.

And its list of insurers (https://www.stedi.com/docs/healthcare/api-reference/get-search-payers):

    GET https://healthcare.us.stedi.com/2024-04-01/payers/search?query=<an id or a name>

A read of Stedi's own public list: no patient is named in it, and a test key reads it too.
"""
from __future__ import annotations

import logging
from typing import Any

from app.config import settings
from app.domain.errors import (
    CredentialsRejected, IntegrationError, ProviderBusy, ProviderUnavailable, RequestRefused, UnexpectedAnswer,
)
from app.domain.operations import RequestNotSent
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.http_client import ProviderErrors, call_provider
from app.integrations.eligibility.ports import InsurerNotCarried

logger = logging.getLogger(__name__)

CHECK_PATH = "/eligibility-check"
PAYERS_PATH = "/payers/search"
# Stedi returns 10 to 100 insurers a page; the nearest come first, and one page of them is plenty
# to choose from.
PAYERS_PAGE = 20
# Stedi could not route the question to this insurer: the insurers' reject codes 79 and T4, or
# Stedi's own message for an id it does not know or does not carry checks for. Should Stedi
# reword the message, the refusal is still a refusal: only which of the two our team is told differs.
UNROUTABLE = frozenset({"79", "T4"})
NOT_CONFIGURED = "is not configured"


class StediUnavailableError(ProviderUnavailable):
    pass


class StediNotReachedError(StediUnavailableError, RequestNotSent):
    """No connection could be opened: nothing was sent."""


class StediBusyError(StediUnavailableError, ProviderBusy):
    """Too many of FumiSync's checks are open at once (429): nothing was asked, and it is no outage."""


class StediAuthError(CredentialsRejected):
    """FumiSync's key was refused, or is not set."""


class StediRequestError(RequestRefused):
    """Stedi refused the question before any insurer saw it."""


class StediInsurerNotCarriedError(StediRequestError, InsurerNotCarried):
    """Stedi does not know the insurer's id, or does not carry its eligibility checks."""


ERRORS = ProviderErrors(name="The eligibility service", unavailable=StediUnavailableError,
                        not_reached=StediNotReachedError, rejected=StediAuthError, refused=StediRequestError,
                        busy=StediBusyError, refused_hint="the question was not one it takes")
# FumiSync's one account: an outage there is everyone's, so one breaker.
_BREAKER = CircuitBreaker(max_failures=5, reset_timeout=30, half_open_max_calls=1, name="stedi")


async def check(body: dict[str, Any], *, within: float) -> Any:
    """Send one eligibility question; Stedi's JSON answer, as it came."""
    key = settings.stedi_api_key.strip()
    if not key:
        raise StediAuthError("FumiSync is not connected to the eligibility service yet")
    try:
        return await call_provider(method="POST", url=settings.stedi_base_url.rstrip("/") + CHECK_PATH,
                                   headers={"Authorization": key, "Content-Type": "application/json"},
                                   breaker=_BREAKER, errors=ERRORS, timeout=within, json=body)
    except StediRequestError as refused:
        response = getattr(refused.__cause__, "response", None)
        codes, message = _refusal(response)
        # The codes only: Stedi's messages can repeat what was sent.
        logger.error("The eligibility service refused a check before asking the insurer",
                     extra={"http_status": getattr(response, "status_code", None), "reject_codes": sorted(codes)})
        if codes & UNROUTABLE or NOT_CONFIGURED in message.lower():
            raise StediInsurerNotCarriedError(str(refused)) from refused.__cause__
        raise
    except IntegrationError:
        raise
    except ValueError as unread:
        # A 200 whose body is not JSON (a proxy's page, a cut-off answer): an insurer may have been asked.
        raise UnexpectedAnswer("The eligibility service answered with something other than JSON") from unread


async def search_payers(query: str, *, waiting: bool = False) -> Any:
    """Stedi's dental insurers nearest to an id or a name, as it sends them. waiting: a person is
    waiting on a page, so one try and a short wait; else the usual tries of a background read."""
    key = settings.stedi_api_key.strip()
    if not key:
        raise StediAuthError("FumiSync is not connected to the eligibility service yet")
    return await call_provider(method="GET", url=settings.stedi_payers_url.rstrip("/") + PAYERS_PATH,
                               headers={"Authorization": key}, breaker=_BREAKER, errors=ERRORS,
                               params={"query": query, "coverageTypes": "dental", "pageSize": PAYERS_PAGE},
                               timeout=8.0 if waiting else 15.0, read_tries=1 if waiting else 3)


def _refusal(response) -> tuple[set[str], str]:
    """The insurers' reject codes in a refusal's body, and Stedi's own message, if it has any."""
    try:
        body = response.json()
    except Exception:
        return set(), ""
    if not isinstance(body, dict):
        return set(), ""
    errors = body.get("errors") if isinstance(body.get("errors"), list) else []
    codes = {str(error.get("code")).strip().upper() for error in errors if isinstance(error, dict) and error.get("code")}
    return codes, str(body.get("message") or "")
