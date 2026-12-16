"""GoHighLevel as a CrmAdapter: its workflow webhook, in the core's words.

A clinic's GoHighLevel workflow posts one appointment per webhook to its own clinic URL,
with our secret in the X-Webhook-Secret header and the fields the workflow maps
(Webhook_requests): event_id is GoHighLevel's appointment id, contact_id its contact id.
"""
from typing import Any, Mapping

from app.integrations.crm.ghl.account import GhlAccount
from app.integrations.crm.ghl.client import GHL
from app.integrations.crm.ghl.statuses import to_core
from app.integrations.crm.ports import AppointmentChange
from app.integrations.crm.ghl.schemas import Webhook_requests
from app.security.webhook_secret import WEBHOOK_SECRET_HEADER, verify_webhook_secret_header


class GhlCrm:
    name = "ghl"
    display_name = "GoHighLevel"

    def check_sender(self, *, headers: Mapping[str, str], body: bytes, stored_secret: str | None) -> None:
        # Raises HTTPException (403 missing or wrong secret, 500 if the clinic has none).
        verify_webhook_secret_header(provided_secret=headers.get(WEBHOOK_SECRET_HEADER),
                                     stored_secret_encrypted=stored_secret)

    def read_events(self, body: Any) -> list[dict]:
        return [Webhook_requests.model_validate(body).model_dump()]

    def to_change(self, event: dict) -> AppointmentChange:
        status, broken_kind = to_core(event.get("status"))
        return AppointmentChange(
            appointment_ref=event.get("event_id") or "", contact_ref=event.get("contact_id") or "",
            first_name=event.get("first_name") or "", last_name=event.get("last_name") or "",
            birth_date=event.get("BirthDate"), gender=event.get("Gender"), phone=event.get("WirelessPhone"),
            email=event.get("Email"), address=event.get("Address"),
            date=event.get("Date") or "", start_time=event.get("start_time") or "", end_time=event.get("end_time") or "",
            # GoHighLevel's word ("confirmed") in the core's ("Scheduled"); a workflow that already
            # sends the core's words keeps working.
            status=status, broken_kind=broken_kind, calendar_ref=event.get("calendar_id") or "",
            # The workflow fills "Note"; "Notes" is the older optional field.
            note=event.get("Note") or event.get("Notes") or "",
            comm_log=event.get("commslog") or "", popup=event.get("pop_up") or "",
        )

    async def calendar_account(self, *, api_key: str, account_ref: str, calendar_ref: str) -> str | None:
        # GET /calendars/{id} answers {"calendar": {..., "locationId": "..."}}.
        reply = await GHL(api_key, account_ref, None).get_calendar(calendar_ref)
        calendar = reply.get("calendar") if isinstance(reply, dict) else None
        location = calendar.get("locationId") if isinstance(calendar, dict) else None
        return location.strip() if isinstance(location, str) and location.strip() else None

    async def calendars(self, *, api_key: str, account_ref: str) -> list[tuple[str, str]] | None:
        # GET /calendars/?locationId= answers {"calendars": [{"id", "name", "isActive", ...}]}.
        # A calendar switched off in GoHighLevel books nothing, so it is not offered.
        reply = await GHL(api_key, account_ref, None).get_calendars()
        rows = reply.get("calendars") if isinstance(reply, dict) else None
        if not isinstance(rows, list):
            return None
        found = []
        for row in rows:
            if not isinstance(row, dict) or row.get("isActive") is False:
                continue
            calendar_id, name = row.get("id"), row.get("name")
            if isinstance(calendar_id, str) and calendar_id.strip():
                found.append((calendar_id.strip(), name.strip() if isinstance(name, str) and name.strip()
                              else calendar_id.strip()))
        return sorted(found, key=lambda item: item[1].lower())

    async def account_timezone(self, *, api_key: str, account_ref: str) -> str | None:
        # GET /locations/{id} answers {"location": {..., "timezone": "America/Chicago"}}.
        # Older locations may carry legacy names such as "US/Central"; the core compares
        # clocks, not names, so those still match.
        reply = await GHL(api_key, account_ref, None).get_location()
        location = reply.get("location") if isinstance(reply, dict) else None
        timezone = location.get("timezone") if isinstance(location, dict) else None
        return timezone.strip() if isinstance(timezone, str) and timezone.strip() else None

    def account(self, *, api_key: str, account_ref: str, timezone: str) -> GhlAccount:
        return GhlAccount(GHL(api_key, account_ref, None), timezone=timezone)
