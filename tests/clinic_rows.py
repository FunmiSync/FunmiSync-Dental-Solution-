"""A test clinic's two connections (clinic_integrations), saved as registration saves them."""
from app.security.encryption import encrypt_secret
from app.services.clinic_connections import new_connections


def connections(*, developer_key="key", customer_key="key", api_key="key", location_id="location",
                calendar_id="calendar", crm_type="ghl", emr_type="opendental", webhook_secret=None, by=None):
    """webhook_secret: a known one, for tests that send webhooks; otherwise a random one."""
    rows = new_connections(crm_type=crm_type, emr_type=emr_type, developer_key=developer_key,
                           customer_key=customer_key, crm_api_key=api_key, location_id=location_id,
                           calendar_id=calendar_id, by=by)
    if webhook_secret is not None:
        rows[1].webhook_secret = encrypt_secret(webhook_secret)
    return rows


def lookup(rows):
    """For a SimpleNamespace clinic: its connection(kind), as RegisteredClinics.connection."""
    return lambda kind: next((row for row in rows if row.kind == kind), None)
