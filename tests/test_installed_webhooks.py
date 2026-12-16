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
7. The system's word that comes before FumiSync saved its write is kept for it, never lost
   (review, 2026-12-16), and let go after an hour.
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

from app.integrations.practice.nexhealth.client import NexHealthNotFoundError, NexHealthUnavailableError
from app.integrations.practice.ports import ChairBooking
from app.integrations.practice.nexhealth.webhooks import read_message, signed_by_nexhealth
from app.models.entities import (
    Appointments, AppointmentSyncLog, ExternalOperation, Patients, PracticeWrite, PracticeWriteAnswer, QuarantinedRow,
    SyncDirection, SyncStatus, UserNotification,
)
from app.security.encryption import encrypt_secret, hash_lookup
from app.services import installed_webhooks, practice_writes, quarantine, reconciliation_service, sync_log_service
from app.services.external_operations import stored_request
from app.services.reconciliation_checks import HAPPENED, created_appointment_finding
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


_last_event = [datetime.min.replace(tzinfo=timezone.utc)]


def _event_time() -> datetime:
    """When NexHealth dates a message sent now: later than the one before, as it would be."""
    _last_event[0] = max(_now(), _last_event[0] + timedelta(milliseconds=1))
    return _last_event[0]


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _message(event_name: str, appointment: dict, *, subdomain: str = LINK["subdomain"],
             happened: datetime | None = None) -> dict:
    return {"institution_id": 1, "subdomain": subdomain, "webhook_subscription_id": 2, "resource_type": "Appointment",
            "event_name": event_name, "event_time": _stamp(happened or _event_time()),
            "data": {"appointment": {"location_id": LOCATION, **appointment}}}


class FakeClient:
    """The NexHealth client part practice_writes uses."""

    def __init__(self):
        self.rows = {}
        self.updates = []
        self.created = []
        self.lose_answer = None  # "after": NexHealth books it, its answer is lost; "before": lost before

    async def appointment(self, appointment_id):
        if appointment_id not in self.rows:
            raise NexHealthNotFoundError("Appointment not found")
        return self.rows[appointment_id]

    async def update_appointment(self, appointment_id, appt):
        self.updates.append((appointment_id, appt))
        return {"id": appointment_id, **appt}

    async def create_appointment(self, appt):
        if self.lose_answer == "before":
            raise NexHealthUnavailableError("Dentrix could not be reached")
        self.created.append(appt)
        if self.lose_answer == "after":
            raise NexHealthUnavailableError("Dentrix could not be reached")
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

    async def sent(self, action="created", status="Scheduled", start=None, sent_from=None) -> PracticeWrite:
        start = start or self.visit
        return await practice_writes.expect(self.db, self.harbour, self.sync_log, action=action, apt_num=OLD, chair=328984,
                                            start=start, end=start + timedelta(minutes=30), status=status,
                                            sent_from=sent_from or _now(), logs=AppointmentSyncLogService(self.db))

    async def kept(self):
        return (await self.db.scalars(select(PracticeWriteAnswer))).all()

    async def take(self, event_name, appointment, *, happened=None):
        body, headers = _signed(_message(event_name, appointment, happened=happened))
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

    def test_a_signature_of_any_characters_is_refused_not_a_crash(self):
        body, headers = _signed(_message("appointment_updated", {"id": OLD}))
        for odd in ("é" * 64, "\u2603", "", "  "):
            self.assertFalse(signed_by_nexhealth(body, secret=SECRET, timestamp=headers["timestamp"], signature=odd))
        self.assertFalse(signed_by_nexhealth(b"[" * 100000, secret=SECRET, **headers))  # too deep to read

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


class HeldMessageTests(WebhookTestCase):
    """A message signed by NexHealth that FumiSync cannot read or place is held for our team before it
    is answered (services.quarantine; owner, 2026-12-16), never dropped."""

    async def held(self):
        return (await self.db.scalars(select(QuarantinedRow).execution_options(populate_existing=True))).all()

    async def test_a_result_about_an_appointment_without_its_id_is_held_as_the_clinics(self):
        self.assertEqual(await self.take("appointment_updated.failed", {"start_time": "2026-12-20T15:00:00.000Z"}),
                         "held")
        [row] = await self.held()
        self.assertEqual((row.clinic_id, row.source, row.provider, row.state), (self.harbour.id, "message", "dentrix",
                                                                                "held"))
        self.assertEqual(row.reason, "UnexpectedAnswer: A message about an appointment without its id")
        self.accept.assert_not_awaited()
        outcome = await quarantine.replay(self.db, row.id, quarantine.Whose(self.harbour.id), by="Funmi")
        self.assertEqual(outcome, "still unreadable")

    async def test_a_signed_message_that_is_not_json_is_held_as_nobodys(self):
        body, headers = _signed({"subdomain": LINK["subdomain"]})
        body = body[:-1]  # cut short on the way
        from app.integrations.practice.nexhealth.webhooks import signed_by_nexhealth
        timestamp = headers["timestamp"]
        headers["signature"] = hmac.new(SECRET.encode(), f"{timestamp}.{base64.b64encode(body).decode()}".encode(),
                                        hashlib.sha256).hexdigest()
        self.assertTrue(signed_by_nexhealth(body, secret=SECRET, **headers))
        self.assertEqual(await installed_webhooks.take(self.db, body=body, headers=headers), "held")
        [row] = await self.held()
        self.assertEqual((row.clinic_id, row.dso_id, row.provider), (None, None, "nexhealth"))

    async def test_an_unsigned_message_is_refused_never_held(self):
        body, headers = _signed({"subdomain": LINK["subdomain"]}, secret="another")
        with self.assertRaises(PermissionDenied):
            await installed_webhooks.take(self.db, body=b"{not json", headers=headers)
        self.assertEqual(await self.held(), [])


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

    async def resent_with_lost_answer(self, when):
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row()
        self.client.lose_answer = when
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.client.lose_answer = None
        for _ in range(2):  # before the dental system is read for it, nothing more is sent
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        operation = await self.db.scalar(select(ExternalOperation).where(ExternalOperation.resource_id == write.id))
        self.assertEqual((operation.action, operation.state), ("appointment_create", "uncertain"))
        return write, operation

    async def test_a_booking_sent_again_whose_answer_was_lost_is_never_booked_twice(self):
        # Review, 2026-12-16: NexHealth booked the one sent again, but its answer never came back;
        # it was sent once more, and the patient was booked twice.
        write, operation = await self.resent_with_lost_answer("after")
        self.assertEqual(len(self.client.created), 1)
        # The stuck-operations check reads the chair's day, and finds the booking there.
        visit = ChairBooking(NEW, 548955094, self.visit, self.visit + timedelta(minutes=30))
        finding = created_appointment_finding([visit], stored_request(operation), timedelta(minutes=20))
        self.assertEqual(finding.outcome, HAPPENED)
        await reconciliation_service.resolve(self.db, operation.id, happened=True, resolved_by="automatic check",
                                             note=finding.evidence, fields=finding.fields)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)  # its id came from the journal, not a new booking
        await self.db.refresh(write)
        await self.db.refresh(self.appointment)
        self.assertEqual((write.state, write.apt_num, write.resends, self.appointment.AptNum), ("pending", NEW, 1, NEW))
        await self.db.refresh(operation)
        self.assertEqual(operation.state, "applied")

    async def test_a_booking_sent_again_found_not_made_is_sent_again(self):
        write, operation = await self.resent_with_lost_answer("before")
        self.assertEqual(self.client.created, [])
        await reconciliation_service.resolve(self.db, operation.id, happened=False, resolved_by="automatic check")
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num, write.resends), ("pending", NEW, 1))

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


class WhichWriteTests(WebhookTestCase):
    """Review, 2026-12-16: NexHealth's words name the appointment, not the write. A late word on an
    older change, or the same failure sent again, settled the newer one."""

    def shows(self, start):
        at = start.replace(tzinfo=timezone.utc)
        return self.row(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)))

    async def test_a_late_word_on_an_older_change_never_settles_the_newer(self):
        earlier, later = self.visit + timedelta(hours=1), self.visit + timedelta(hours=3)
        await self.sent(action="updated", start=earlier, sent_from=_now() - timedelta(minutes=10))
        await self.sent(action="updated", start=later, sent_from=_now() - timedelta(minutes=1))
        five_minutes_ago = _now() - timedelta(minutes=5)  # before the newer change was sent
        for word in ("appointment_updated.timed_out", "appointment_updated.failed"):
            self.assertEqual(await self.take(word, self.shows(earlier), happened=five_minutes_ago), "earlier")
        await self.take("appointment_updated", self.shows(earlier), happened=five_minutes_ago)
        self.assertEqual(await self.take("appointment_updated.complete", self.shows(earlier)), "waiting")  # not what it sent
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(await self.bells(), [])
        await self.take("appointment_updated", self.shows(later))  # its own word
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_the_same_failure_sent_again_after_the_change_was_resent_is_not_a_second_one(self):
        moved = self.visit + timedelta(hours=2)
        await self.sent(action="updated", start=moved)
        failed_at = _event_time()
        self.assertEqual(await self.take("appointment_updated.failed", self.shows(moved), happened=failed_at), "resend")
        self.client.rows[OLD] = self.shows(moved)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        # NexHealth never had our 2xx for the failure, so it sends it again: the same word.
        self.assertEqual(await self.take("appointment_updated.failed", self.shows(moved), happened=failed_at), "earlier")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)  # nothing to resend
        self.assertEqual(await self.bells(), [])
        await self.take("appointment_updated", self.shows(moved))  # the change sent again is written
        self.assertEqual(await self.shown(), ("processed", "Synced"))


class SweepTroubleTests(WebhookTestCase):
    """Review, 2026-12-16: a rollback expired the rows the sweep had loaded, and reading the next
    one raised, so the clinic's other writes and the clinics after it were never reached."""

    async def test_one_write_in_trouble_never_stops_the_next(self):
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        second = PracticeWrite(id=uuid4(), clinic_id=self.harbour.id, kind="create", apt_num=OLD + 1,
                               sent={"start": "x", "end": "y", "chair": 328984, "cancelled": False},
                               starts_at=_now() + timedelta(days=2), sent_at=_now(), state="resend", resends=0)
        self.db.add(second)
        await self.db.commit()
        self.client.rows[OLD + 1] = self.row(id=OLD + 1, foreign_id="5522")  # in the dental system after all

        async def read(appointment_id):
            if appointment_id == OLD:
                await self.db.scalar(select(PracticeWrite.id).limit(1))  # inside a transaction
                raise RuntimeError("connection dropped")
            return self.client.rows[appointment_id]

        self.client.appointment = read
        with self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(second)
        self.assertEqual(second.state, "written")

    async def test_one_clinic_in_trouble_never_stops_the_others(self):
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.db.add(PracticeWrite(id=uuid4(), clinic_id=self.lagoon.id, kind="create", apt_num=OLD + 2,
                                  sent={"start": "x", "end": "y", "chair": None, "cancelled": False},
                                  starts_at=_now() + timedelta(days=2), sent_at=_now(), state="resend", resends=0))
        await self.db.commit()
        reached = []

        async def resend(db, clinic_id):
            reached.append(clinic_id)
            if len(reached) == 1:
                raise RuntimeError("connection dropped")
            return 1

        @asynccontextmanager
        async def held(db, clinic_id):  # the clinic's lock (PostgreSQL's) is free
            yield

        with patch.object(practice_writes, "resend_for_clinic", resend), \
                patch.object(practice_writes, "clinic_sync_lock", held), \
                self.assertLogs("app.services.practice_writes", "ERROR"):
            done = await practice_writes.resend_due(self.db)
        self.assertEqual(set(reached), {self.harbour.id, self.lagoon.id})
        self.assertEqual(done["settled"], 1)


class ChangeTests(WebhookTestCase):
    async def test_a_change_is_written_once_the_appointment_shows_it(self):
        moved = self.visit + timedelta(hours=2)
        await self.sent(action="updated", start=moved)
        # The front desk changed something else meanwhile: ours still waits, and theirs goes on.
        self.assertEqual(await self.take("appointment_updated", self.row()), "taken")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        at = moved.replace(tzinfo=timezone.utc)
        self.assertEqual(await self.take("appointment_updated", self.row(
            start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)))), "taken")
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(self.accept.await_count, 2)  # both went on to the intake, which drops our own

    async def test_a_change_showing_another_chair_or_length_is_not_written(self):
        moved = self.visit + timedelta(hours=2)
        await self.sent(action="updated", start=moved)
        at = moved.replace(tzinfo=timezone.utc)
        for wrong in ({"operatory_id": 328985, "end_time": _iso(at + timedelta(minutes=30))},
                      {"end_time": _iso(at + timedelta(hours=2))}):
            await self.take("appointment_updated", self.row(start_time=_iso(at), **wrong))
            self.assertEqual(await self.shown(), ("pending", "Pending"))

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


class EarlyWordTests(WebhookTestCase):
    """Review, 2026-12-16: the clinic's server wrote it before FumiSync had noted it Pending."""

    async def test_a_booking_written_before_it_was_saved_is_synced_once_saved(self):
        self.assertEqual(await self.take("appointment_insertion.complete", self.row(foreign_id="5521")), "kept")
        [word] = await self.kept()
        self.assertEqual(set(word.shown), set(practice_writes.ANSWER_KEYS))  # no patient details kept
        write = await self.sent()
        self.assertEqual(write.state, "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(await self.kept(), [])  # taken

    async def test_words_kept_are_taken_in_the_order_they_came(self):
        await self.take("appointment_insertion.failed", self.row())
        await self.take("appointment_insertion.complete", self.row(foreign_id="5521"))  # run again by support
        write = await self.sent()
        self.assertEqual((write.state, write.answer), ("written", "appointment_insertion.complete"))

    async def test_a_change_written_before_it_was_saved_is_synced_once_saved(self):
        moved = self.visit + timedelta(hours=2)
        at = moved.replace(tzinfo=timezone.utc)
        shows = self.row(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)))
        before = _now()
        self.assertEqual(await self.take("appointment_updated", shows), "taken")  # it goes on to the intake too
        write = await self.sent(action="updated", start=moved, sent_from=before)
        self.assertEqual(write.state, "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_change_takes_only_what_came_since_it_was_sent(self):
        moved = self.visit + timedelta(hours=2)
        at = moved.replace(tzinfo=timezone.utc)
        await self.take("appointment_updated", self.row(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30))))
        write = await self.sent(action="updated", start=moved, sent_from=_now())  # sent after that word came
        self.assertEqual(write.state, "pending")
        self.assertEqual(await self.shown(), ("pending", "Pending"))

    async def test_a_front_desk_change_to_an_appointment_never_ours_is_not_kept(self):
        await self.take("appointment_updated", self.row(id=OLD + 7))
        self.assertEqual(await self.kept(), [])

    async def test_a_word_that_crossed_the_save_is_taken_by_the_word_itself(self):
        # The word looked for its write a moment before it was saved; the write looked for kept
        # words a moment before the word was kept. The word takes itself once kept.
        write = await self.sent()
        real = practice_writes._open_write
        calls = []

        async def not_yet_then_real(*args):
            calls.append(args)
            return None if len(calls) == 1 else await real(*args)

        with patch.object(practice_writes, "_open_write", not_yet_then_real):
            self.assertEqual(await self.take("appointment_insertion.complete", self.row(foreign_id="5521")), "written")
        await self.db.refresh(write)
        self.assertEqual(write.state, "written")
        self.assertEqual(await self.kept(), [])

    async def test_a_change_written_while_it_was_being_sent_again_is_synced(self):
        moved = self.visit + timedelta(hours=2)
        at = moved.replace(tzinfo=timezone.utc)
        await self.sent(action="updated", start=moved)
        self.assertEqual(await self.take("appointment_updated.failed", self.row()), "resend")
        self.client.rows[OLD] = self.row()
        shows = self.row(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)))
        words = []
        sending = self.client.update_appointment

        async def written_at_once(appointment_id, appt):  # the server writes it before the sweep notes it
            answer = await sending(appointment_id, appt)
            words.append(await self.take("appointment_updated", shows))
            return answer

        self.client.update_appointment = written_at_once
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(words, ["taken"])
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(await self.kept(), [])

    async def test_a_word_no_write_took_is_let_go_after_an_hour(self):
        await self.take("appointment_insertion.complete", self.row(id=OLD + 9))
        [word] = await self.kept()
        word.received_at = _now() - practice_writes.KEEP - timedelta(minutes=1)
        await self.db.commit()
        await practice_writes.resend_due(self.db)
        self.assertEqual(await self.kept(), [])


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
