"""NexHealth's Synchronizer API (https://docs.nexhealth.com): how FumiSync reaches Dentrix, Eaglesoft and
Dentrix Enterprise.

NexHealth's Synchronizer is a program installed on the office's server. It reads the dental system
every few minutes (a gap of up to 20 minutes is normal, by NexHealth's docs) and writes what
FumiSync asks on its next cycle. FumiSync never talks to the office's server: every call goes to
NexHealth.

- One API key for FumiSync (settings.nexhealth_api_key), never one per clinic. It is exchanged
  for a bearer token (POST /authenticates) that lasts an hour in production (a day in the
  sandbox). The token is kept, encrypted, in Redis for every process, and fetched again when
  NexHealth refuses it.
- A clinic is one NexHealth institution (its subdomain) and one of its locations (location_id):
  the clinic's two "keys", saved by FumiSync's team once the program is installed.
- Every answer is wrapped: {code, description, error, data, count, page_info}. Lists come a page
  at a time (per_page up to 1000), the next one asked for with the last page's end_cursor.
- NexHealth takes 1,000 calls a minute per key on patients and appointments, for every clinic
  together. A 429 is no outage (busy): the clinic's line waits and tries again.
- NexHealth's name is never shown to a clinic (owner, 2026-12-15): every message names the clinic's
  dental system, and NexHealth's own error text has its name replaced with that one.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any
from uuid import UUID

from app.config import settings
from app.domain.errors import (
    CredentialsRejected, IncompleteAnswer, NotFound, ProviderBusy, ProviderUnavailable, RequestRefused,
    UnexpectedAnswer,
)
from app.domain.operations import RequestNotSent
from app.infrastructure.cache.resilience import decode_cached_text, encode_cache_payload, optional_cache
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.http_client import ProviderErrors, call_provider
from app.infrastructure.queue import cache_redis
from app.security.encryption import fingerprint_value

logger = logging.getLogger(__name__)

API_VERSION = "v3.0.0"
# NexHealth's refusal to change what the clinic's server has not written yet (NexHealthNotWrittenError).
NOT_WRITTEN_YET = re.compile(r"not synced with the pms|live client", re.IGNORECASE)
PAGE_SIZE = 1000          # NexHealth's largest page
INSURANCE_PAGE = 50       # one patient's plans: a handful at most
TOKEN_SECONDS = 50 * 60   # kept this long: a production token lasts an hour


# NexHealth's own names for the shared failures (app.domain.errors). Never shown: their messages
# name the clinic's dental system (errors_for).
class NexHealthAuthError(CredentialsRejected):
    pass


class NexHealthUnavailableError(ProviderUnavailable):
    pass


class NexHealthNotReachedError(NexHealthUnavailableError, RequestNotSent):
    """No connection could be opened: nothing was sent."""


class NexHealthBusyError(NexHealthUnavailableError, ProviderBusy):
    """NexHealth asked FumiSync to slow down (429): nothing was done, and it is no outage."""


class NexHealthNotWrittenError(NexHealthUnavailableError, RequestNotSent):
    """NexHealth refused to change a record the program on the clinic's server has not written to
    the dental system yet, or while that server is off ("not synced with the PMS and/or a live
    client", seen in the sandbox 2026-12-16). Nothing was done: tried again later, as an outage."""


class NexHealthRequestError(RequestRefused):
    pass


class NexHealthNotFoundError(NexHealthRequestError, NotFound):
    """NexHealth has no such record (404): an appointment deleted in the dental system, for one."""


@lru_cache(maxsize=16)
def errors_for(system: str) -> ProviderErrors:
    """The shared errors, named with the clinic's dental system ("Dentrix"), never NexHealth."""
    return ProviderErrors(name=system, unavailable=NexHealthUnavailableError, not_reached=NexHealthNotReachedError,
                          rejected=NexHealthAuthError, refused=NexHealthRequestError,
                          not_found=NexHealthNotFoundError, busy=NexHealthBusyError,
                          refused_hint="check the clinic's chairs and dentists, and the patient's details")


@lru_cache(maxsize=1024)
def clinic_breaker(clinic_id: UUID) -> CircuitBreaker:
    """One clinic's failures must not stop other clinics' calls."""
    return CircuitBreaker(max_failures=5, reset_timeout=30, half_open_max_calls=1, name=f"nexhealth:{clinic_id}")


# Signing in is FumiSync's, for every clinic: its own breaker.
_SIGN_IN_BREAKER = CircuitBreaker(max_failures=5, reset_timeout=30, half_open_max_calls=1, name="nexhealth:sign-in")


# ------------------------------------------------------------------ the token

# This process's copy: {Redis key: (token, time.time() it stops being used)}.
_tokens: dict[str, tuple[str, float]] = {}


def _token_key(api_key: str) -> str:
    # Under a fingerprint: neither the key nor the token is ever a Redis key.
    return f"nexhealth:token:{fingerprint_value(api_key, length=24)}"


@optional_cache
async def _kept_token(name: str) -> dict | None:
    return decode_cached_text(await cache_redis.get(name))


@optional_cache
async def _keep_token(name: str, token: str, until: float) -> None:
    await cache_redis.set(name, encode_cache_payload({"token": token, "until": until}),
                          ex=max(1, int(until - time.time())))


@optional_cache
async def _forget_kept_token(name: str) -> None:
    await cache_redis.delete(name)


async def _token(system: str, *, fresh: bool = False) -> str:
    """A bearer token for FumiSync's key: this process's, then the one kept in Redis, else a new
    one. fresh: NexHealth refused the last one, so it is dropped and a new one fetched."""
    api_key = settings.nexhealth_api_key.strip()
    if not api_key:
        raise NexHealthAuthError(f"FumiSync is not connected to {system} yet")
    name = _token_key(api_key)
    if fresh:
        _tokens.pop(name, None)
        await _forget_kept_token(name)
    else:
        kept = _tokens.get(name)
        if kept is not None and kept[1] > time.time():
            return kept[0]
        shared = await _kept_token(name)
        if isinstance(shared, dict) and isinstance(shared.get("token"), str) and float(shared.get("until") or 0) > time.time():
            _tokens[name] = (shared["token"], float(shared["until"]))
            return shared["token"]
    try:
        answer = await call_provider(method="POST", url=f"{_base_url()}/authenticates",
                                     headers={"Nex-Api-Version": API_VERSION, "Authorization": api_key},
                                     breaker=_SIGN_IN_BREAKER, errors=errors_for(system), timeout=15.0)
    except CredentialsRejected as exc:
        logger.error("NexHealth refused FumiSync's API key")
        raise NexHealthAuthError(f"{system} refused FumiSync's connection") from exc
    data, _ = unwrap(answer, system, "signing in")
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise UnexpectedAnswer(f"{system} answered signing in without a token")
    until = time.time() + TOKEN_SECONDS
    _tokens[name] = (token, until)
    await _keep_token(name, token, until)
    return token


def _base_url() -> str:
    return settings.nexhealth_base_url.rstrip("/")


# ------------------------------------------------------------------ answers

def unwrap(answer: Any, system: str, what: str) -> tuple[Any, dict]:
    """NexHealth's envelope: (data, page_info). An answer that is not one, or says it failed
    (code false), is refused, never read as empty."""
    if not isinstance(answer, dict):
        raise UnexpectedAnswer(f"{system} answered {what} with {'null' if answer is None else type(answer).__name__}")
    if answer.get("code") is not True:
        raise NexHealthRequestError(f"{system} refused {what}: {said(answer, system) or 'no reason given'}")
    page_info = answer.get("page_info")
    return answer.get("data"), page_info if isinstance(page_info, dict) else {}


def said(answer: Any, system: str) -> str:
    """What NexHealth's answer says went wrong, with its name replaced by the dental system's."""
    if not isinstance(answer, dict):
        return ""
    errors = answer.get("error")
    parts = [str(item) for item in errors] if isinstance(errors, list) else [str(errors)] if errors else []
    if not parts and isinstance(answer.get("description"), str):
        parts = [answer["description"]]
    return re.sub(r"nex\s*health", system, "; ".join(parts), flags=re.IGNORECASE)[:300]


def utc_text(moment: datetime) -> str:
    """A moment as NexHealth reads it (YYYY-MM-DDThh:mm:ss+0000)."""
    if moment.tzinfo is None:
        raise ValueError("NexHealth needs a moment with its timezone")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def _status_of(exc: BaseException) -> int | None:
    response = getattr(exc.__cause__, "response", None)
    return getattr(response, "status_code", None)


def _reason_of(exc: BaseException, system: str) -> str:
    response = getattr(exc.__cause__, "response", None)
    try:
        return said(response.json(), system) if response is not None else ""
    except ValueError:
        return ""


# ------------------------------------------------------------------ the client

class NexHealthApi:
    """One clinic's NexHealth location, reached with FumiSync's key."""

    def __init__(self, clinic, keys: Mapping[str, str | None], *, system: str,
                 allow_switched_off: bool = False) -> None:
        """keys: the clinic's subdomain and location_id, readable. No I/O happens here."""
        self.system = system
        self.errors = errors_for(system)
        if clinic.is_disabled and not allow_switched_off:
            raise NexHealthAuthError("Clinic is disabled")
        self.subdomain = (keys.get("subdomain") or "").strip()
        location = (keys.get("location_id") or "").strip()
        if not self.subdomain or not location.isdigit():
            raise NexHealthAuthError(f"The clinic is not connected to {system} yet")
        self.location_id = int(location)
        self.cb = clinic_breaker(clinic.id)

    async def _call(self, method: str, path: str, *, what: str, params: dict | None = None, json: dict | None = None,
                    at_location: bool = True, read_tries: int = 5, timeout: float = 15.0) -> tuple[Any, dict]:
        """One call, signed in: (data, page_info). A refused token is fetched again and the call
        made once more; NexHealth did nothing with the first."""
        query = {"subdomain": self.subdomain, **({"location_id": self.location_id} if at_location else {}),
                 **(params or {})}
        for attempt in range(2):
            token = await _token(self.system, fresh=attempt > 0)
            headers = {"Nex-Api-Version": API_VERSION, "Authorization": f"Bearer {token}"}
            try:
                answer = await call_provider(method=method, url=f"{_base_url()}{path}", headers=headers,
                                             breaker=self.cb, errors=self.errors, timeout=timeout,
                                             read_tries=read_tries, params=query, json=json)
            except CredentialsRejected as exc:
                if attempt == 0 and _status_of(exc) == 401:
                    continue  # the token ran out early: a new one
                reason = _reason_of(exc, self.system)
                raise NexHealthAuthError(f"{self.system} does not let FumiSync reach this clinic"
                                         + (f": {reason}" if reason else "")) from exc
            except NotFound:
                raise
            except RequestRefused as exc:
                reason = _reason_of(exc, self.system)
                if NOT_WRITTEN_YET.search(reason):
                    raise NexHealthNotWrittenError(
                        f"{self.system} cannot take {what} yet: the program on the clinic's server has not written "
                        f"it to {self.system}, or the server is off") from exc
                if reason:
                    raise NexHealthRequestError(f"{self.system} refused {what}: {reason}") from exc
                raise
            return unwrap(answer, self.system, what)
        raise AssertionError("unreachable")

    async def _record(self, method: str, path: str, *, what: str, field: str | None = None, **kwargs) -> dict:
        data, _ = await self._call(method, path, what=what, **kwargs)
        if field is not None:
            data = data.get(field) if isinstance(data, dict) else None
        if not isinstance(data, dict):
            raise UnexpectedAnswer(f"{self.system} answered {what} without a record")
        return data

    async def every_page(self, path: str, *, what: str, params: dict, pages: int, read_tries: int = 5,
                         timeout: float = 30.0) -> list[dict] | None:
        """Every record of a list, a page at a time; None when they could not all be read in
        `pages` pages. A record on two pages (the list changed while being read) is kept once."""
        records: list[dict] = []
        seen: set[Any] = set()
        cursor: str | None = None
        for _ in range(pages):
            query = {**params, "per_page": PAGE_SIZE, **({"end_cursor": cursor} if cursor else {})}
            data, page_info = await self._call("GET", path, what=what, params=query, read_tries=read_tries,
                                               timeout=timeout)
            if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
                raise UnexpectedAnswer(f"{self.system} answered {what} with something other than a list of records")
            for row in data:
                if row.get("id") not in seen:
                    seen.add(row.get("id"))
                    records.append(row)
            next_cursor = page_info.get("end_cursor")
            if not page_info.get("has_next_page"):
                return records
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                raise UnexpectedAnswer(f"{self.system} said {what} has more pages, without the next one")
            cursor = next_cursor
        return None

    # -------------------------------------------------- the location

    async def location(self, *, read_tries: int = 5, timeout: float = 15.0) -> dict:
        """The clinic's location: its name, tz, map_by_operatory, insert_appt_client."""
        return await self._record("GET", f"/locations/{self.location_id}", what="the clinic's location",
                                  at_location=False, read_tries=read_tries, timeout=timeout)

    async def sync_status(self) -> list[dict]:
        """How the program on the office's server last read and wrote: read_status and
        write_status ("green" or "red"), with when. [] when NexHealth has nothing to say."""
        data, _ = await self._call("GET", "/sync_status", what="the sync status", at_location=False,
                                   params={"location_ids[]": self.location_id}, read_tries=2, timeout=10.0)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    async def operatories(self) -> list[dict] | None:
        return await self.every_page("/operatories", what="the clinic's chairs", params={}, pages=5, read_tries=2,
                                     timeout=10.0)

    async def providers(self) -> list[dict] | None:
        return await self.every_page("/providers", what="the clinic's dentists", params={}, pages=5, read_tries=2,
                                     timeout=10.0)

    # -------------------------------------------------- appointments

    async def appointments(self, start: datetime, end: datetime, *, pages: int, operatory: int | None = None,
                           patient: int | None = None, updated_since: datetime | None = None) -> list[dict] | None:
        """Appointments starting from start up to end (moments), all of them: cancelled, missed and
        blocks of time included. None when they could not all be read in `pages` pages."""
        params: dict[str, Any] = {"start": utc_text(start), "end": utc_text(end)}
        if operatory is not None:
            params["operatory_ids[]"] = operatory
        if patient is not None:
            params["patient_ids[]"] = patient
        if updated_since is not None:
            params["updated_since"] = utc_text(updated_since)
        return await self.every_page("/appointments", what="the clinic's appointments", params=params, pages=pages)

    async def appointment(self, appointment_id: int) -> dict:
        return await self._record("GET", f"/appointments/{appointment_id}", what="an appointment", at_location=False)

    async def create_appointment(self, appt: dict) -> dict:
        """POST /appointments: 201 and the appointment, its id NexHealth's. The program on the
        office's server writes it to the dental system on its next cycle."""
        return await self._record("POST", "/appointments", what="a new appointment", field="appt",
                                  json={"appt": appt})

    async def update_appointment(self, appointment_id: int, appt: dict) -> dict:
        """PATCH /appointments/{id}: only the fields sent change."""
        return await self._record("PATCH", f"/appointments/{appointment_id}", what="an appointment change",
                                  field="appt", at_location=False, json={"appt": appt})

    # -------------------------------------------------- webhook subscriptions

    async def subscriptions(self, endpoint_id: int) -> list[dict]:
        """The practice's subscriptions on FumiSync's webhook endpoint (its subdomain's)."""
        data, _ = await self._call("GET", f"/webhook_endpoints/{endpoint_id}/webhook_subscriptions",
                                   what="the webhook subscriptions", at_location=False, read_tries=2, timeout=15.0)
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    async def subscribe(self, endpoint_id: int, *, resource_type: str, event: str) -> dict:
        """One subscription: the practice's `event`s on `resource_type` go to FumiSync's endpoint.
        The subdomain goes in the query string: NexHealth refuses it in the body (403)."""
        return await self._record("POST", f"/webhook_endpoints/{endpoint_id}/webhook_subscriptions",
                                  what="a webhook subscription", at_location=False,
                                  json={"resource_type": resource_type, "event": event})

    # -------------------------------------------------- patients

    async def patients(self, *, name: str, date_of_birth: str | None) -> list[dict] | None:
        params = {"name": name, **({"date_of_birth": date_of_birth} if date_of_birth else {})}
        return await self.every_page("/patients", what="a patient search", params=params, pages=5)

    async def patient(self, patient_id: int) -> dict:
        return await self._record("GET", f"/patients/{patient_id}", what="a patient", at_location=False)

    async def create_patient(self, body: dict) -> dict:
        """POST /patients: 201 for a new patient (200 for one NexHealth matched, when asked to)."""
        return await self._record("POST", "/patients", what="a new patient", field="user", json=body)

    async def add_alert(self, patient_id: int, note: str) -> dict:
        """A patient alert: the note staff see when they open the patient."""
        return await self._record("POST", f"/patients/{patient_id}/alerts", what="a patient alert",
                                  at_location=False, json={"patient_alert": {"note": note}})

    # -------------------------------------------------- insurance on file (read only)

    async def insurance_coverages(self, patient_id: int) -> list[dict]:
        """A patient's active plans (GET /insurance_coverages?patient_id=): member ID, relationship
        to the policyholder, priority (lowest first), dental or medical, and the plan's id. A
        patient NexHealth does not have is a 404. NexHealth reads insurance from a practice only
        once it is switched on for FumiSync's key (its "financial data"; on in the sandbox)."""
        data, page_info = await self._call("GET", "/insurance_coverages", what="a patient's insurance",
                                           params={"patient_id": patient_id, "per_page": INSURANCE_PAGE},
                                           at_location=False)
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise UnexpectedAnswer(f"{self.system} answered a patient's insurance with something other than a list")
        if page_info.get("has_next_page"):
            raise IncompleteAnswer(f"{self.system} holds more plans for one patient than FumiSync reads")
        return data

    async def insurance_coverage(self, coverage_id: int) -> dict:
        """One plan of a patient, with its policyholder (subscriber: id, name, date_of_birth),
        which the list leaves out."""
        return await self._record("GET", f"/insurance_coverages/{coverage_id}", what="a patient's plan",
                                  at_location=False)

    async def insurance_plan(self, plan_id: int) -> dict:
        """An insurance plan: the insurer's name, its electronic id (payer_id) and the group."""
        return await self._record("GET", f"/insurance_plans/{plan_id}", what="an insurance plan",
                                  at_location=False)


# ------------------------------------------------------------------ FumiSync's webhook endpoint

_ACCOUNT_BREAKER = CircuitBreaker(max_failures=5, reset_timeout=30, half_open_max_calls=1, name="nexhealth:account")


async def _account_call(method: str, path: str, *, what: str, json: dict | None = None) -> Any:
    """A call about FumiSync's own NexHealth account, not a clinic's: our team's tool only."""
    for attempt in range(2):
        token = await _token("NexHealth", fresh=attempt > 0)
        try:
            answer = await call_provider(method=method, url=f"{_base_url()}{path}",
                                         headers={"Nex-Api-Version": API_VERSION, "Authorization": f"Bearer {token}"},
                                         breaker=_ACCOUNT_BREAKER, errors=errors_for("NexHealth"), timeout=15.0,
                                         read_tries=2, json=json)
        except CredentialsRejected as exc:
            if attempt == 0 and _status_of(exc) == 401:
                continue
            raise
        data, _ = unwrap(answer, "NexHealth", what)
        return data
    raise AssertionError("unreachable")


async def webhook_endpoints() -> list[dict]:
    data = await _account_call("GET", "/webhook_endpoints", what="the webhook endpoints")
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


async def create_webhook_endpoint(target_url: str) -> dict:
    """FumiSync's one endpoint. Its answer holds the secret_key, shown this once."""
    data = await _account_call("POST", "/webhook_endpoints", what="a webhook endpoint",
                               json={"target_url": target_url})
    if not isinstance(data, dict) or not data.get("id"):
        raise UnexpectedAnswer("NexHealth answered a new webhook endpoint without its id")
    return data

