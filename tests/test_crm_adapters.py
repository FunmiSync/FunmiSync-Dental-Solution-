"""Each CRM adapter reads its own webhook correctly, and the webhook route routes by the URL.

The route tests use the real app with a fake database: the CRM's name in the URL picks
the adapter, which checks the sender before it reads the body.
"""
from types import SimpleNamespace
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ports import CrmAdapter
from app.integrations.crm.registry import crm_adapter_for
from app.security.encryption import encrypt_secret
from local_database import fake_async_session
from clinic_rows import connections, lookup


def ghl_payload(**overrides):
    return dict(event_id="apt-1", contact_id="contact-1", commslog="Called", status="Scheduled",
                Date="2026-12-01", start_time="09:00", end_time="09:30", first_name="Ann", last_name="Cole",
                BirthDate="1990-01-01", Gender="Female", calendar_id="calendar", Note="Bring x-rays",
                WirelessPhone="000", Email="ann@example.com", PriProv="1") | overrides


class GhlAdapterTests(unittest.TestCase):
    def test_it_is_a_crm_adapter_found_by_its_url_name(self):
        self.assertIsInstance(GhlCrm(), CrmAdapter)
        self.assertIsInstance(crm_adapter_for("GHL"), GhlCrm)
        self.assertIsNone(crm_adapter_for("hubspot"))  # not built yet

    def test_its_fields_become_an_appointment_change(self):
        [event] = GhlCrm().read_events(ghl_payload())
        change = GhlCrm().to_change(event)
        self.assertEqual((change.appointment_ref, change.contact_ref, change.patient_name, change.birth_date),
                         ("apt-1", "contact-1", "Ann Cole", "1990-01-01"))
        self.assertEqual((change.date, change.start_time, change.end_time, change.status, change.calendar_ref),
                         ("2026-12-01", "09:00", "09:30", "Scheduled", "calendar"))
        self.assertEqual((change.note, change.comm_log, change.popup, change.phone), ("Bring x-rays", "Called", "", "000"))

    def test_the_older_notes_field_is_read_when_note_is_empty(self):
        change = GhlCrm().to_change(ghl_payload(Note="", Notes="From the older field"))
        self.assertEqual(change.note, "From the older field")

    def test_a_payload_it_would_never_send_is_refused(self):
        with self.assertRaises(ValidationError):
            GhlCrm().read_events(ghl_payload(event_id=" "))


class GhlTimezoneTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_location_timezone_comes_from_its_settings(self):
        replies = (({"location": {"id": "loc-1", "timezone": "America/Chicago"}}, "America/Chicago"),
                   ({"location": {"timezone": " US/Central "}}, "US/Central"),
                   ({"location": {"timezone": ""}}, None), ({"location": {}}, None), ({}, None), ([], None))
        for reply, expected in replies:
            with self.subTest(reply=reply), \
                    patch("app.integrations.crm.ghl.client.call_provider", AsyncMock(return_value=reply)) as call:
                self.assertEqual(await GhlCrm().account_timezone(api_key="token", account_ref="loc-1"), expected)

        sent = call.await_args.kwargs
        self.assertEqual((sent["method"], sent["url"]), ("GET", "https://services.leadconnectorhq.com/locations/loc-1"))
        self.assertEqual(sent["headers"]["Authorization"], "Bearer token")
        # Someone is waiting on the registration form: one try, five seconds at most.
        self.assertEqual((sent["read_tries"], sent["timeout"]), (1, 5.0))


class WebhookRouteTests(unittest.TestCase):
    def setUp(self):
        from main import app
        from app.infrastructure.database import get_db
        self.app = app
        self.db = fake_async_session()
        self.clinic = SimpleNamespace(id=uuid4(), crm_type="ghl", is_disabled=False, dso_id=None,
                                      connection=lookup(connections(webhook_secret="webhook-secret")),
                                      webhook_auth_failure_count=0, last_webhook_auth_failed_at=None)
        self.db.scalar.return_value = self.clinic
        app.dependency_overrides[get_db] = lambda: self.db
        patcher = patch("app.infrastructure.middleware.async_redis", SimpleNamespace(eval=AsyncMock(return_value=1)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def post(self, body, *, secret="webhook-secret", crm="ghl"):
        headers = {"X-Webhook-Secret": secret} if secret else {}
        return self.client.post(f"/webhook/{crm}/{self.clinic.id}", json=body, headers=headers)

    def test_a_wrong_secret_is_refused_before_the_body_is_read(self):
        with patch("app.controllers.webhooks.webhook_crm.record_webhook_auth_failure", AsyncMock()) as recorded:
            response = self.post({"not": "a valid payload"}, secret="wrong")
        self.assertEqual((response.status_code, response.json()["detail"]), (403, "Invalid webhook secret"))
        recorded.assert_awaited_once()  # counted for clinic health, as before

    def test_a_bad_body_from_the_real_sender_gets_the_usual_422(self):
        response = self.post(ghl_payload(start_time="nine"))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"][0]["loc"][0], "body")

    def test_a_good_webhook_is_queued(self):
        with patch("app.controllers.webhooks.webhook_crm.accept_webhook_event",
                   AsyncMock(return_value={"status": 202, "job_id": "job", "message": "Webhook queued successfully",
                                           "clinic": str(self.clinic.id), "crm_type": "ghl"})) as accept:
            response = self.post(ghl_payload())
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(accept.await_args.kwargs["payload"]["event_id"], "apt-1")  # stored as GoHighLevel sent it

    def test_after_a_rotation_the_route_says_which_secret_came(self):
        # The CRM sending the new secret stops the old one (services.crm_webhook_service.note_secret_used).
        rows = connections(webhook_secret="new-secret")
        rows[1].previous_webhook_secret = encrypt_secret("webhook-secret")
        rows[1].previous_secret_until = datetime.now(timezone.utc) + timedelta(hours=1)
        self.clinic.connection = lookup(rows)
        for secret, used in (("webhook-secret", 1), ("new-secret", 0)):
            with self.subTest(secret=secret), \
                 patch("app.controllers.webhooks.webhook_crm.note_secret_used", AsyncMock()) as noted, \
                 patch("app.controllers.webhooks.webhook_crm.accept_webhook_event",
                       AsyncMock(return_value={"status": 202, "job_id": "job", "message": "queued",
                                               "clinic": str(self.clinic.id), "crm_type": "ghl"})):
                self.assertEqual(self.post(ghl_payload(), secret=secret).status_code, 202)
            self.assertEqual(noted.await_args.args[1:], (self.clinic, used))

    def test_a_crm_the_clinic_does_not_use_is_an_incorrect_url(self):
        response = self.post(ghl_payload(), crm="hubspot")
        self.assertEqual((response.status_code, response.json()["detail"]), (403, "incorrect webhook url"))


if __name__ == "__main__":
    unittest.main()
