"""Compatibility module: these helpers moved to where they belong.

  OpenDental request bodies   app.integrations.practice.opendental.payloads
  OpenDental times, patterns  app.integrations.practice.opendental.scheduling
  CRM calendar -> chairs      app.services.booking_rules
  GoHighLevel request bodies  app.integrations.crm.ghl.payloads
  Read retries                app.infrastructure.http_client
Kept so existing imports (core.utils) keep working; import from the new homes instead.
"""
from app.infrastructure.http_client import retry_with_backoff
from app.integrations.crm.ghl.payloads import create_appointments, create_contacts, update_appointments
from app.integrations.practice.opendental.payloads import (
    appointment_payload, appointment_payload_update, create_commlog, create_pops, patient_payload,
)
from app.integrations.practice.opendental.scheduling import (
    check_time_slot, fmt, get_pattern_from_od, opendental_pattern_time_build,
)
from app.services.booking_rules import chairs_for as opendental_get_operatory_status

retry_with_bak_off = retry_with_backoff
