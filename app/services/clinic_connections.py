"""A clinic's connections: its dental system and its CRM (models.ClinicIntegrations).

Each connection keeps its provider's private values in credentials, by name, each encrypted
on its own. The names are listed here, per provider: a new provider adds its names, the
table stays as it is. Nothing here calls a provider.

The CRM's connection also keeps the webhook secret. After a rotation the previous secret
works for PREVIOUS_SECRET_WORKS (or until the CRM first sends the new one), so the clinic
has time to paste the new one into its CRM workflow.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from uuid import UUID

from app.models.entities import ClinicIntegrations, RegisteredClinics
from app.security.encryption import decode_secret, encrypt_secret
from app.services.clinic_health import as_utc

PRACTICE = "practice"
CRM = "crm"

# The private values each provider needs, by name. GoHighLevel's calendar id is not a key, but
# it has always been kept encrypted; it is the calendar appointments from OpenDental are booked
# on, so a connection without it is not complete.
CREDENTIAL_NAMES = {
    "opendental": ("developer_key", "customer_key"),
    "ghl": ("api_key", "calendar_id"),
}

PREVIOUS_SECRET_WORKS = timedelta(hours=24)


def encrypted(values: dict[str, str]) -> dict[str, str]:
    """Credentials as they are saved: each value encrypted on its own."""
    return {name: encrypt_secret(value) for name, value in values.items()}


def credential(connection: ClinicIntegrations | None, name: str) -> str | None:
    """One saved value, readable; None when it is missing or cannot be decrypted."""
    if connection is None:
        return None
    value = (connection.credentials or {}).get(name)
    try:
        return decode_secret(value) if value else None
    except Exception:
        return None


def is_complete(connection: ClinicIntegrations | None) -> bool:
    """Every value its provider needs is there and can be decrypted."""
    if connection is None:
        return False
    names = CREDENTIAL_NAMES.get(connection.provider)
    return bool(names) and all(credential(connection, name) for name in names)


def new_webhook_secret() -> str:
    return secrets.token_urlsafe(32)


def new_connections(*, crm_type: str, developer_key: str, customer_key: str, crm_api_key: str,
                    location_id: str, calendar_id: str, by: UUID | None) -> list[ClinicIntegrations]:
    """A new clinic's two connections, with its first webhook secret."""
    return [
        ClinicIntegrations(kind=PRACTICE, provider="opendental",
                           credentials=encrypted({"developer_key": developer_key, "customer_key": customer_key}),
                           keys_changed_by=by),
        ClinicIntegrations(kind=CRM, provider=crm_type.strip().lower(),
                           credentials=encrypted({"api_key": crm_api_key, "calendar_id": calendar_id}),
                           account_ref=location_id, webhook_secret=encrypt_secret(new_webhook_secret()),
                           keys_changed_by=by),
    ]


def connection_for(clinic: RegisteredClinics, kind: str) -> ClinicIntegrations:
    """The clinic's connection of this kind, made empty if it has none yet: a clinic
    registered by the code before clinic_integrations, after its migration ran, gets its
    connections from the settings page."""
    connection = clinic.connection(kind)
    if connection is None:
        provider = "opendental" if kind == PRACTICE else (clinic.crm_type or "").strip().lower()
        connection = ClinicIntegrations(kind=kind, provider=provider, credentials={})
        clinic.integrations.append(connection)
    return connection


def webhook_secrets_now(connection: ClinicIntegrations | None, now: datetime) -> list[str | None]:
    """The secrets a webhook may carry now: the current one first (None if it cannot be read),
    then the previous one while it still works."""
    if connection is None or not connection.webhook_secret:
        return []
    current = _readable(connection.webhook_secret)
    previous = None
    if connection.previous_webhook_secret and previous_secret_works(connection, now):
        previous = _readable(connection.previous_webhook_secret)
    return [current] + ([previous] if previous else [])


def previous_secret_works(connection: ClinicIntegrations, now: datetime) -> bool:
    until = connection.previous_secret_until
    if until is None or not connection.previous_webhook_secret:
        return False
    return now < as_utc(until)


def _readable(value: str) -> str | None:
    try:
        return decode_secret(value)
    except Exception:
        return None
