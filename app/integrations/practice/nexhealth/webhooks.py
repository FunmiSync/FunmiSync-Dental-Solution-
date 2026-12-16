"""NexHealth's webhook messages: checked to be NexHealth's, then read (owner, 2026-12-16).

FumiSync has one endpoint at NexHealth, for every practice (services.installed_webhooks). Each
message names the practice (subdomain) and the appointment, which names its location. Signed: the
signature header is the HMAC-SHA256, hex, of "<timestamp header>.<the body, base64>", keyed with the
endpoint's secret_key. NexHealth's docs sign the body as received; their example signs it written
compactly, so either is taken.

Payloads carry no event id, and an event is sent again only when FumiSync did not answer 2xx: a
copy is dropped where it is taken (a change the CRM already shows, a write already settled).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass

from app.domain.errors import UnexpectedAnswer
from app.domain.ids import exact_id

CHANGED = ("appointment_created", "appointment_updated")   # read from the dental system, or our change done
INSERTION = "appointment_insertion"                         # a booking FumiSync sent: .complete, .failed, ...
RESULTS = ("complete", "failed", "timed_out", "incomplete")


@dataclass(frozen=True)
class Message:
    subdomain: str
    location_id: int | None
    event: str               # "appointment_updated", "appointment_insertion", ...
    result: str | None       # "complete", "failed", "timed_out", "incomplete"; None for a plain event
    appointment: dict | None

    @property
    def name(self) -> str:
        return f"{self.event}.{self.result}" if self.result else self.event


def signed_by_nexhealth(body: bytes, *, timestamp: str | None, signature: str | None, secret: str) -> bool:
    if not secret or not timestamp or not signature:
        return False
    bodies = [body]
    try:
        compact = json.dumps(json.loads(body), separators=(",", ":"), ensure_ascii=False).encode()
    except (ValueError, UnicodeDecodeError):
        compact = None
    if compact is not None and compact != body:
        bodies.append(compact)
    given = signature.strip().lower()
    for signed in bodies:
        message = f"{timestamp.strip()}.{base64.b64encode(signed).decode()}"
        expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, given):
            return True
    return False


def read_message(body: bytes) -> Message:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise UnexpectedAnswer("A webhook message that is not JSON") from exc
    if not isinstance(data, dict):
        raise UnexpectedAnswer("A webhook message that is not an object")
    subdomain = data.get("subdomain")
    event_name = data.get("event_name")
    if not isinstance(subdomain, str) or not subdomain.strip() or not isinstance(event_name, str):
        raise UnexpectedAnswer("A webhook message without its practice or event")
    event, _, result = event_name.strip().partition(".")
    payload = data.get("data")
    appointment = payload.get("appointment") if isinstance(payload, dict) else None
    appointment = appointment if isinstance(appointment, dict) else None
    location_id = exact_id(appointment.get("location_id")) if appointment is not None else None
    return Message(subdomain=subdomain.strip(), location_id=location_id, event=event,
                   result=result or None, appointment=appointment)
