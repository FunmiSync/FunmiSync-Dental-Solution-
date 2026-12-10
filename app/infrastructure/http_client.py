"""One way to call an outside system's HTTP API, shared by every integration.

Each integration's client adds what is particular to its vendor (base URL, sign-in
headers, fields every request needs) and calls call_provider, which does the rest:
- the clinic's circuit breaker, so a dead system is not hammered;
- one client per event loop, reused from call to call so its connections are too, and
  never keeping a cookie (one clinic's answer must not travel with another's request);
- reads are retried after random, growing waits, or as long as the system asks
  (Retry-After), for at most MAX_RETRY_WAIT in all; writes are sent once, because a write
  that timed out may already have been done, and the operation journal decides what
  happens next;
- HTTP failures become the vendor's subclass of the shared errors in app.domain.errors;
  a failure before the request left (breaker open, no connection) is also RequestNotSent,
  so the operation journal knows the provider cannot have acted on it;
- a vendor that keeps a pace (pace=, app.infrastructure.pacer) sends each request, each try
  included, in its turn. When it says to slow down (429), every caller of that pace waits as
  long as it asked, and the caller gets the vendor's ProviderBusy: no outage, so the breaker
  counts nothing against it.
"""
import asyncio
import logging
import random
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from app.domain.errors import CredentialsRejected, ProviderBusy, ProviderUnavailable, RequestRefused
from app.domain.operations import RequestNotSent
from app.infrastructure.circuit_breaker import BreakerCall, CircuitBreaker, CircuitBreakerOpenError
from app.infrastructure.pacer import PaceBusy, Pacer

logger = logging.getLogger(__name__)

# Worth trying again: the system is busy or failing, not refusing.
TRANSIENT_STATUSES = {408, 429}
# Raised before the request left our server (no connection, or none free to send on).
NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Waiting between one read's tries, in all. A longer wait is the caller's: a clinic's line
# pauses and tries again later, instead of a worker sleeping on one request.
MAX_RETRY_WAIT = 20.0
# A system that says to slow down without saying how long: every caller of its pace waits this long.
SLOW_DOWN_SECONDS = 5.0
# Per event loop (a process, or a worker job): connections to all systems together.
LIMITS = httpx.Limits(max_connections=50, max_keepalive_connections=10, keepalive_expiry=30)

# One client per event loop, so calls reuse open connections instead of opening one (and
# doing a TLS handshake) per request and per retry. The API runs one loop for its life and
# closes the client when it stops (main.lifespan); each worker job runs its own loop
# (asyncio.run) and closes its client as the job ends (workers.appointments._run_job).
# A client is never used on another loop than the one it was made on.
_shared: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None


def _new_client(**options) -> httpx.AsyncClient:
    # A jar that accepts no cookie: one clinic's session must never be sent with another's
    # request. Every system is signed in to with headers, on each request.
    no_cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))
    return httpx.AsyncClient(limits=LIMITS, cookies=no_cookies, **options)


def shared_client() -> httpx.AsyncClient:
    """This event loop's client, made on first use."""
    global _shared
    loop = asyncio.get_running_loop()
    if _shared is None or _shared[0] is not loop:
        _shared = (loop, _new_client())
    return _shared[1]


async def close_shared_client() -> None:
    """Close this event loop's client, if it has one: when the API stops, as a job ends."""
    global _shared
    if _shared is not None and _shared[0] is asyncio.get_running_loop():
        client, _shared = _shared[1], None
        await client.aclose()


def is_transient(status_code: int) -> bool:
    return status_code in TRANSIENT_STATUSES or status_code >= 500


async def retry_with_backoff(func, retries: int = 5, base_delay: int = 1,
                             retry_on: tuple = (httpx.HTTPStatusError, httpx.RequestError), *,
                             max_wait: float = MAX_RETRY_WAIT):
    """Call func until it succeeds. Only for reads.

    Between tries it waits a random time up to 1, 2, 4... seconds ("full jitter": callers that
    failed together do not all come back at the same moment), or, when the system says how
    long (Retry-After), that long. It stops early, raising the last error, rather than wait
    more than max_wait in all."""
    waited = 0.0
    for attempt in range(retries):
        try:
            return await func()
        except retry_on as e:
            if isinstance(e, httpx.HTTPStatusError) and not is_transient(e.response.status_code):
                raise
            if attempt == retries - 1:
                raise
            asked = _retry_after(e)
            delay = asked if asked is not None else random.uniform(0, base_delay * 2 ** attempt)
            if waited + delay > max_wait:
                logger.warning("Read retry %s failed (%s); not waiting %.1fs more", attempt + 1,
                               type(e).__name__, delay)
                raise
            logger.warning("Read retry %s failed (%s); waiting %.1fs", attempt + 1, type(e).__name__, delay)
            await asyncio.sleep(delay)
            waited += delay
    raise ValueError("Failed after max retries")


def _retry_after(error: Exception) -> float | None:
    """Seconds the system asked us to wait (Retry-After: seconds, or an HTTP date), or None
    when it did not say, or said something that cannot be read."""
    if not isinstance(error, httpx.HTTPStatusError):
        return None
    return _asked_wait(error.response)


def _asked_wait(response: httpx.Response) -> float | None:
    value = (response.headers.get("Retry-After") or "").strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


@dataclass(frozen=True)
class ProviderErrors:
    """The vendor's own names for the shared errors, and how its messages read."""
    name: str                                   # "OpenDental", "GoHighLevel"
    unavailable: type[ProviderUnavailable] = ProviderUnavailable
    rejected: type[CredentialsRejected] = CredentialsRejected
    refused: type[RequestRefused] = RequestRefused
    refused_hint: str = "check the request"
    # Unavailable, and certainly not sent: a subclass of `unavailable` and of RequestNotSent.
    not_reached: type[ProviderUnavailable] | None = None
    # 404, the record asked for does not exist: a subclass of `refused` and of NotFound.
    not_found: type[RequestRefused] | None = None
    # 429 is no outage for a vendor whose calls are paced: a subclass of `unavailable` and of
    # ProviderBusy. Without it, 429 is `unavailable`, as any other failure to answer.
    busy: type[ProviderBusy] | None = None


async def call_provider(*, method: str, url: str, headers: dict, breaker: CircuitBreaker,
                        errors: ProviderErrors, timeout: float = 15.0, read_tries: int = 5,
                        pace: Pacer | None = None, **kwargs) -> Any:
    """Send one request and return its JSON body, or raise one of the vendor's errors.

    read_tries: how many times a GET is tried. Background work can wait for 5; a person
    waiting on a page cannot, so their reads use 1 and a short timeout.
    pace: the vendor's pace for this account. Each try waits for its turn no longer than
    `timeout`; none in time raises the vendor's busy error, and nothing is sent."""
    if not breaker.allow_request():
        raise CircuitBreakerOpenError("Circuit breaker OPEN: Too many recent failures. Try again later")

    async def send():
        async with (pace.turn(timeout) if pace is not None else nullcontext()) as turn:
            response = await shared_client().request(method, url, headers=headers, timeout=timeout, **kwargs)
            if response.status_code == 429 and turn is not None:
                # Every caller of this pace waits, not only this one: the system is full for all of them.
                await turn.hold(_asked_wait(response) or SLOW_DOWN_SECONDS)
        response.raise_for_status()
        return response

    # Every way this call ends reports to the breaker, or frees its trial slot (BreakerCall).
    with BreakerCall(breaker) as call:
        try:
            response = await retry_with_backoff(send, retries=read_tries) if method.upper() == "GET" else await send()
        except PaceBusy as exc:
            # Nothing was sent, so nothing is said about the system (the breaker frees its trial slot).
            raise (errors.busy or ProviderBusy)(f"{errors.name} is busy with FumiSync's other calls",
                                                retry_after=exc.retry_after) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in {401, 403}:
                call.success()  # bad keys are not an outage; other clinics' calls are fine
                raise errors.rejected(f"{errors.name} rejected clinic credentials") from exc
            if status == 429 and errors.busy is not None:
                call.success()  # it answered: asking to slow down is no outage
                raise errors.busy(f"{errors.name} asked FumiSync to slow down",
                                  retry_after=_retry_after(exc)) from exc
            if is_transient(status):
                call.failure()
                raise errors.unavailable(f"{errors.name} is temporarily unavailable") from exc
            call.success()
            if status == 404 and errors.not_found is not None:
                raise errors.not_found(f"{errors.name} has no such record") from exc
            raise errors.refused(f"{errors.name} rejected the request; {errors.refused_hint}") from exc
        except NOT_SENT_ERRORS as exc:
            call.failure()
            raise (errors.not_reached or errors.unavailable)(f"{errors.name} could not be reached") from exc
        except httpx.RequestError as exc:
            call.failure()
            raise errors.unavailable(f"{errors.name} connection failed") from exc
        call.success()
    return response.json()
