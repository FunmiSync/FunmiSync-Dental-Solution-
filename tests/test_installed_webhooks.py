"""NexHealth's webhook, and what became of the bookings FumiSync sent through it (owner, 2026-12-16:
changes come by webhook, the read every 30 minutes is the safety net; a booking reads Pending
until the clinic's server writes it, then Synced).

1. A message is taken only with FumiSync's endpoint signature, and goes to the clinic at the
   subdomain and location it names; one for no clinic of ours is dropped.
2. A change read from the dental system goes to the same intake as Open Dental's webhook.
3. A booking sent reads Pending; written: Synced; timed out: Failed, with a bell notice.
4. Not written: looked at first (written after all: Synced), else cancelled in NexHealth and sent
   once more, our records following the new booking; not written again: Failed, with a bell.
5. A change sent is written once the appointment shows it; one not written is sent again.
6. Our team's tool links the clinic's location and subscribes its practice, once per event.
"""
import base64
import hashlib
import hmac
import io
import json
import unittest
from argparse import Namespace
from contextlib import asynccontextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select

from app.integrations.practice.nexhealth.client import NexHealthNotFoundError
from app.integrations.practice.nexhealth.webhooks import read_message, signed_by_nexhealth
from app.models.entities import (
    Appointments, AppointmentSyncLog, Patients, PracticeWrite, SyncDirection, SyncStatus, UserNotification,
)
from app.security.encryption import encrypt_secret, hash_lookup
from app.services import installed_webhooks, practice_writes, sync_log_service
from app.services.appointment_sync_log_helper import AppointmentSyncLogService
from app.services.errors import PermissionDenied
from test_clinic_team import setUpModule, tearDownModule  # noqa: F401  (the module's guards)
from test_installed_systems import LINK, InstalledTestCase
import tools.installed_systems as tool

SECRET = "whsec-test-secret"
OLD, NEW = 1850853409, 1850860001
LOCATION = int(LINK["location_id"])


def _now():
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _signed(payload: dict, *, secret: str = SECRET, compact: bool = False) -> tuple[bytes, dict]:
    body = json.dumps(payload, separators=(",", ":") if compact else None).encode()
    timestamp = "2026-12-16T10:00:00Z"
    signature = hmac.new(secret.encode(), f"{timestamp}.{base64.b64encode(body).decode()}".encode(),
                         hashlib.sha256).hexdigest()
    return body, {"timestamp": timestamp, "signature": signature}


def _message(event_name: str, appointment: dict, *, subdomain: str = LINK["subdomain"]) -> dict:
    return {"institution_id": 1, "subdomain": subdomain, "webhook_subscription_id": 2, "resource_type": "Appointment",
            "event_name": event_name, "event_time": "2026-12-16T10:00:00.000Z",
            "data": {"appointment": {"location_id": LOCATION, **appointment}}}


class FakeClient:
    """The NexHealth client part practice_writes uses."""

    def __init__(self):
        self.rows = {}
        self.updates = []
        self.created = []

    async def appointment(self, appointment_id):
        if appointment_id not in self.rows:
            raise NexHealthNotFoundError("Appointment not found")
        return self.rows[appointment_id]

    async def update_appointment(self, appointment_id, appt):
        self.updates.append((appointment_id, appt))
        return {"id": appointment_id, **appt}

    async def create_appointment(self, appt):
        self.created.append(appt)
        return {"id": NEW, **appt}


class WebhookTestCase(InstalledTestCase):
    """Harbour is linked to green-river / 361482; a visit two days ahead was booked from the CRM."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.linked()
        self.install.subdomain, self.install.location_id = LINK["subdomain"], LOCATION
        self.visit = (_now() + timedelta(days=2)).replace(minute=0, second=0, microsecond=0, tzinfo=None)
        patient = Patients(contact_id=encrypt_secret("contact-x"), contact_id_hash=hash_lookup("contact-x"),
                           Gender=encrypt_secret("Unknown"), phone=encrypt_secret(""), clinic_id=self.harbour.id,
                           pat_num=548955094)
        self.db.add(patient)
        await self.db.commit()
        self.appointment = Appointments(clinic_id=self.harbour.id, pat_id=patient.id, AptNum=OLD, event_id="ghl-1", status="Scheduled",
                                        date=self.visit.date().isoformat(), start_time=f"{self.visit:%Y-%m-%d %H:%M:%S}",
                                        end_time=f"{self.visit + timedelta(minutes=30):%Y-%m-%d %H:%M:%S}",
                                        calendar_id="cal-hyg")
        self.sync_log = AppointmentSyncLog(clinic_id=self.harbour.id, direction=SyncDirection.CRM_TO_OD,
                                           appointment_status="Scheduled", sync_status=SyncStatus.PROCESSED,
                                           change_key=str(uuid4()), apt_num=OLD, operation="created")
        self.db.add_all([self.appointment, self.sync_log])
        await self.db.commit()
        self.client = FakeClient()
        self.system = type("System", (), {"client": self.client, "name": "Dentrix"})()
        self.accept = AsyncMock(return_value={"queued": 1})
        for active in (patch("app.services.appointment_sync_log_helper.publish_sync_log_changed", AsyncMock()),
                       patch.object(installed_webhooks.settings, "nexhealth_webhook_secret", SECRET),
                       patch.object(installed_webhooks, "accept_practice_changes", self.accept),
                       patch.object(practice_writes, "practice_system_for", lambda clinic: self.system)):
            active.start()
            self.addCleanup(active.stop)

    async def sent(self, action="created", status="Scheduled", start=None) -> PracticeWrite:
        start = start or self.visit
        return await practice_writes.expect(self.db, self.harbour, self.sync_log, action=action, apt_num=OLD, chair=328984,
                                            start=start, end=start + timedelta(minutes=30), status=status,
                                            logs=AppointmentSyncLogService(self.db))

    async def take(self, event_name, appointment):
        body, headers = _signed(_message(event_name, appointment))
        return await installed_webhooks.take(self.db, body=body, headers=headers)

    async def shown(self):
        await self.db.refresh(self.sync_log)
        row = sync_log_service.serialize_key(self.sync_log, self.harbour)
        return row.status, row.status_label

    async def bells(self):
        return (await self.db.scalars(select(UserNotification).where(UserNotification.kind == practice_writes.BELL))).all()

    def row(self, **fields):
        start = self.visit.replace(tzinfo=timezone.utc)
        return {"id": OLD, "patient_id": 548955094, "provider_id": 544055329, "operatory_id": 328984,
                "start_time": _iso(start), "end_time": _iso(start + timedelta(minutes=30)), "note": "Cleaning",
                "cancelled": False, "foreign_id": None, "last_sync_time": None, **fields}


class MessageTests(WebhookTestCase):
    def test_the_signature_is_the_body_as_received_or_written_compactly(self):
        payload = _message("appointment_updated", {"id": OLD})
        for compact in (False, True):
            body, headers = _signed(payload, compact=compact)
            self.assertTrue(signed_by_nexhealth(body, secret=SECRET, **headers))
        body, headers = _signed(payload, secret="another")
        self.assertFalse(signed_by_nexhealth(body, secret=SECRET, **headers))
        self.assertFalse(signed_by_nexhealth(body, secret="", **headers))  # no secret set: nothing is taken
        message = read_message(body)
        self.assertEqual((message.subdomain, message.location_id, message.event, message.result),
                         (LINK["subdomain"], LOCATION, "appointment_updated", None))
        self.assertEqual(read_message(_signed(_message("appointment_insertion.timed_out", {"id": OLD}))[0]).result,
                         "timed_out")

    async def test_a_message_not_signed_with_our_secret_is_refused(self):
        body, headers = _signed(_message("appointment_updated", {"id": OLD}), secret="another")
        with self.assertRaises(PermissionDenied):
            await installed_webhooks.take(self.db, body=body, headers=headers)
        self.accept.assert_not_awaited()

    async def test_a_change_goes_to_the_clinic_at_its_location_through_the_same_intake(self):
        row = {"id": 1850870000, "start_time": "2026-12-20T15:00:00.000Z"}
        self.assertEqual(await self.take("appointment_created", row), "taken")
        [call] = self.accept.await_args_list
        self.assertEqual(call.args[1].id, self.harbour.id)
        self.assertEqual(call.kwargs["events"], [{"appointment": {"location_id": LOCATION, **row}, "timezone": "UTC"}])

    async def test_a_message_for_no_clinic_of_ours_is_dropped(self):
        body, headers = _signed(_message("appointment_updated", {"id": OLD}, subdomain="someone-else"))
        self.assertEqual(await installed_webhooks.take(self.db, body=body, headers=headers), "ignored")
        body, headers = _signed({"subdomain": LINK["subdomain"], "event_name": "sync_status_read_change.red", "data": {}})
        self.assertEqual(await installed_webhooks.take(self.db, body=body, headers=headers), "ignored")
        self.accept.assert_not_awaited()


class AddressTests(unittest.TestCase):
    """Which route each webhook address reaches in the app as it runs. The CRMs'
    /webhook/{crm_type}/{clinic_id} once took NexHealth's address (2026-12-16, seen live: 422)."""

    def reached(self, path):
        from sqlalchemy.orm import configure_mappers
        from starlette.routing import Match
        configure_mappers()
        from main import app
        scope = {"type": "http", "method": "POST", "path": path, "root_path": ""}
        for route in app.router.routes:
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return route.endpoint.__name__
        return None

    def test_each_webhook_address_reaches_its_own_route(self):
        clinic = "3f2a6c1e-8b4d-4c2a-9e1f-0a7b5c3d2e10"
        self.assertEqual(self.reached("/webhook/practice/nexhealth"), "installed_practice_webhook")
        self.assertEqual(self.reached(f"/webhook/practice/opendental/{clinic}"), "practice_webhook")
        self.assertEqual(self.reached(f"/webhook/practice/opendental/dso/{clinic}"), "shared_practice_webhook")
        self.assertEqual(self.reached(f"/webhook/ghl/{clinic}"), "webhooks")  # the CRM's


class BookingTests(WebhookTestCase):
    async def test_a_booking_reads_pending_until_the_server_writes_it(self):
        await self.sent()
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertIn("Waiting for the clinic's server to write it into Dentrix", self.sync_log.reason)
        totals = await sync_log_service._status_totals(self.db, AppointmentSyncLog.clinic_id == self.harbour.id)
        self.assertEqual((totals.synced_today, totals.in_progress), (0, 1))
        self.assertEqual(await self.take("appointment_insertion.complete", self.row(foreign_id="5521")), "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        totals = await sync_log_service._status_totals(self.db, AppointmentSyncLog.clinic_id == self.harbour.id)
        self.assertEqual((totals.synced_today, totals.in_progress), (1, 0))
        self.accept.assert_not_awaited()  # a write's result is not a change to send to the CRM

    async def test_timed_out_is_failed_and_the_team_is_told_but_a_late_write_stands(self):
        await self.sent()
        self.assertEqual(await self.take("appointment_insertion.timed_out", self.row()), "not_written")
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("did not write this booking into Dentrix before the visit's time", self.sync_log.reason)
        self.assertFalse(self.sync_log.is_billable)
        bells = await self.bells()
        self.assertEqual({bell.user_id for bell in bells}, {self.kemi.id, self.sade.id})
        self.assertIn("did not reach Dentrix", bells[0].message)
        self.assertIn("The sync log shows which patient", bells[0].message)
        # NexHealth's support ran it again: written after all.
        self.assertEqual(await self.take("appointment_insertion.complete", self.row(foreign_id="5521")), "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertTrue(self.sync_log.is_billable)

    async def test_not_written_is_cancelled_then_sent_once_more_and_our_records_follow(self):
        write = await self.sent()
        self.assertEqual(await self.take("appointment_insertion.failed", self.row()), "resend")
        self.client.rows[OLD] = self.row()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [(OLD, {"cancelled": True})])  # cancelled before it is sent again
        [again] = self.client.created
        self.assertEqual(again, {"patient_id": 548955094, "provider_id": 544055329, "operatory_id": 328984,
                                 "start_time": self.row()["start_time"], "end_time": self.row()["end_time"],
                                 "note": "Cleaning"})
        await self.db.refresh(write)
        await self.db.refresh(self.appointment)
        self.assertEqual((write.state, write.apt_num, write.replaced, write.resends), ("pending", NEW, OLD, 1))
        self.assertEqual(self.appointment.AptNum, NEW)
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(self.sync_log.apt_num, NEW)
        self.assertIn("did not write this booking the first time, so it was sent again", self.sync_log.reason)
        # Not written again: Failed, and the team is told.
        self.assertEqual(await self.take("appointment_insertion.failed", {**self.row(), "id": NEW}), "resend")
        self.client.rows[NEW] = {**self.row(), "id": NEW}
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("would not take this booking, even when it was sent again", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_not_written_but_in_the_dental_system_after_all_is_synced_and_not_sent_again(self):
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row(foreign_id="5521")
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        self.assertEqual((self.client.updates, self.client.created), ([], []))
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_switched_off_clinic_sends_nothing_again(self):
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.harbour.is_disabled = True
        await self.db.commit()
        self.client.rows[OLD] = self.row()
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        self.assertEqual(self.client.created, [])
        self.assertEqual(await self.shown(), ("failed", "Failed"))

    async def test_the_sweep_leaves_a_busy_clinic_for_the_next_one(self):
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())

        @asynccontextmanager
        async def busy(db, clinic_id):
            raise practice_writes.ClinicBusyError("busy")
            yield

        with patch.object(practice_writes, "clinic_sync_lock", busy):
            self.assertEqual(await practice_writes.resend_due(self.db), {"clinics": 1, "settled": 0, "busy": 1})
        self.assertEqual(self.client.created, [])


class ChangeTests(WebhookTestCase):
    async def test_a_change_is_written_once_the_appointment_shows_it(self):
        moved = self.visit + timedelta(hours=2)
        await self.sent(action="updated", start=moved)
        # The front desk changed something else meanwhile: ours still waits, and theirs goes on.
        self.assertEqual(await self.take("appointment_updated", self.row()), "taken")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(await self.take("appointment_updated",
                                         self.row(start_time=_iso(moved.replace(tzinfo=timezone.utc)))), "taken")
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(self.accept.await_count, 2)  # both went on to the intake, which drops our own

    async def test_a_cancel_not_written_is_sent_again(self):
        write = await self.sent(action="updated", status="Broken")
        self.assertEqual(write.sent["cancelled"], True)
        self.assertEqual(await self.take("appointment_updated.failed", self.row()), "resend")
        self.accept.assert_not_awaited()
        self.client.rows[OLD] = self.row(foreign_id="5521")
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        self.assertEqual(self.client.updates, [(OLD, {"cancelled": True})])
        self.assertEqual(await self.shown(), ("pending", "Pending"))

    async def test_a_newer_change_settles_an_older_one_still_waiting(self):
        older = await self.sent(action="updated", start=self.visit + timedelta(hours=1))
        newer = await self.sent(action="updated", start=self.visit + timedelta(hours=2))
        await self.db.refresh(older)
        self.assertEqual((older.state, newer.state), ("written", "pending"))


class SubscribeTests(WebhookTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        @asynccontextmanager
        async def same_session():
            yield self.db

        self.made = []
        made = self.made

        class FakeApi:
            def __init__(self, clinic, keys, *, system, allow_switched_off=False):
                self.keys = keys

            async def location(self, **_):
                return {"id": LOCATION, "tz": "UTC", "name": "Green River Dental"}

            async def sync_status(self):
                return [{"read_status": "green", "write_status": "green"}]

            async def subscriptions(self, endpoint_id):
                return [{"resource_type": "Appointment", "event": "appointment_created", "active": True}]

            async def subscribe(self, endpoint_id, *, resource_type, event):
                made.append((endpoint_id, self.keys["subdomain"], event))
                return {"id": len(made)}

        for active in (patch.object(tool, "AsyncSessionLocal", same_session), patch.object(tool, "NexHealthApi", FakeApi),
                       patch.object(tool.line_queue, "ring_account_emails", self.rings["ring_account_emails"]),
                       patch.object(tool.settings, "nexhealth_webhook_endpoint_id", "77")):
            active.start()
            self.addCleanup(active.stop)

    async def test_link_keeps_the_location_and_subscribes_each_event_not_subscribed_yet(self):
        self.install.subdomain = self.install.location_id = None
        await self.db.commit()
        args = Namespace(clinic=self.harbour.id, by="Ayo", subdomain=LINK["subdomain"], location=LOCATION)
        self.assertEqual(await tool.link(args), 0)
        self.assertEqual((self.install.subdomain, self.install.location_id), (LINK["subdomain"], LOCATION))
        self.assertEqual(self.made, [(77, LINK["subdomain"], "appointment_updated"),
                                     (77, LINK["subdomain"], "appointment_insertion")])
        self.assertIsNotNone(self.install.subscribed_at)

    async def test_one_location_links_one_clinic(self):
        self.lagoon.connection("practice").provider = "dentrix"
        lagoon = type(self.install)(clinic_id=self.lagoon.id, installer="clinic_it")
        self.db.add(lagoon)
        await self.db.commit()
        args = Namespace(clinic=self.lagoon.id, by="Ayo", subdomain=LINK["subdomain"], location=LOCATION)
        printed = io.StringIO()
        with redirect_stdout(printed):
            self.assertEqual(await tool.link(args), 1)
        self.assertIn("another clinic is linked to that location already", printed.getvalue())  # Harbour
        self.assertEqual((lagoon.subdomain, lagoon.linked_at, self.made), (None, None, []))


if __name__ == "__main__":
    unittest.main()
