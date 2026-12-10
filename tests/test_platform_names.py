"""Every name people read is the clinic's own dental system and CRM, never a fixed one (the
owner's decision of 2026-12-06): the DSO's clinic list, the alert emails, the sync-log
directions and the audit log's restart row. A made-up "Dentrix" and "HubSpot" prove it.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from app.integrations.crm import registry as crm_registry
from app.integrations.practice import registry as practice_registry
from app.services import alert_emails, clinic_line, dso_clinic_page_service, sync_log_service
from app.services.audit_logs import support
from app.services.clinic_connections import CREDENTIAL_NAMES
from app.services.clinic_health import KEYS_REJECTED, OPENDENTAL_UNREACHABLE
from clinic_rows import connections, lookup

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


class PlatformNamesTests(unittest.TestCase):
    def setUp(self):
        dentrix, hubspot = MagicMock(), MagicMock(display_name="HubSpot")
        dentrix.name = "Dentrix"
        for active in (patch.dict(practice_registry._SYSTEMS, {"dentrix": dentrix}),
                       patch.dict(crm_registry._ADAPTERS, {"hubspot": hubspot}),
                       patch.dict(CREDENTIAL_NAMES, {"dentrix": ("developer_key", "customer_key"),
                                                     "hubspot": ("api_key", "calendar_id")})):
            active.start()
            self.addCleanup(active.stop)
        self.clinic = SimpleNamespace(
            id=uuid4(), dso_id=uuid4(), clinic_name="Harbour", clinic_timezone="UTC", crm_type="hubspot",
            operatory_calendar_map={"Scheduled": [{"calendar_id": "calendar", "operatories": [1]}]},
            connection=lookup(connections(emr_type="dentrix", crm_type="hubspot", webhook_secret="secret")),
            od_health_status=None, od_health_reason=None, od_health_changed_at=None,
            crm_health_status=None, crm_health_reason=None, practice_key_checks=0, sync_paused_until=None,
            last_webhook_auth_failed_at=None, webhook_auth_failure_count=0)

    def test_the_dso_clinic_list(self):
        self.clinic.od_health_status = "auth_failed"
        self.assertEqual(dso_clinic_page_service.clinic_attention_reason(self.clinic, NOW), "Dentrix credentials failed")
        self.clinic.od_health_status, self.clinic.od_health_changed_at = OPENDENTAL_UNREACHABLE, NOW - timedelta(hours=2)
        self.assertEqual(dso_clinic_page_service.clinic_attention_reason(self.clinic, NOW),
                         "Dentrix has not answered since 06 Dec 10:00 (UTC)")

    def test_the_alert_emails(self):
        alert = SimpleNamespace(message="Check the chair map.")
        self.assertEqual(alert_emails._subject(self.clinic),
                         "Action needed: HubSpot changes for Harbour are not reaching Dentrix")
        self.assertIn("sent to Dentrix automatically", alert_emails._body(alert, self.clinic))

    def test_the_sync_log_directions(self):
        self.assertEqual(sync_log_service.direction_label("crm_to_od", self.clinic), "HubSpot -> Dentrix")
        self.assertEqual(sync_log_service.direction_label("od_to_crm", self.clinic), "Dentrix -> HubSpot")

    def test_the_restart_after_new_keys(self):
        self.clinic.od_health_status = KEYS_REJECTED
        db = MagicMock()
        clinic_line.restart_after_new_keys(db, self.clinic, by=support("Funmi"))
        self.assertEqual(db.add.call_args.args[0].summary, "Restarted syncing after new Dentrix keys")
        self.assertIsNone(self.clinic.od_health_status)


if __name__ == "__main__":
    unittest.main()
