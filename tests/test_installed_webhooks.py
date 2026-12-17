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
import time
import unittest
from argparse import Namespace
from contextlib import asynccontextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.integrations.practice.nexhealth.client import (NexHealthNotFoundError, NexHealthNotReachedError,
                                                        NexHealthUnavailableError)
from app.integrations.practice.ports import ChairBooking, PracticeAppointment, PracticeChange
from app.integrations.practice.nexhealth.webhooks import read_message, signed_by_nexhealth
from app.models.entities import (
    Appointments, AppointmentSyncLog, ExternalOperation, InboundEvent, Patients, PracticeWrite, PracticeWriteAnswer,
    QuarantinedRow, RegisteredClinics, SyncDirection, SyncStatus, UserNotification,
)
from app.security.encryption import encrypt_secret, hash_lookup
from app.services import (crm_appointment_service, installed_webhooks, practice_webhook_service, practice_writes,
                          quarantine, reconciliation_service, sync_log_service)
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
        self.down = False  # NexHealth cannot be reached
        self.updates_lost = False  # a change never reaches NexHealth

    async def appointment(self, appointment_id):
        if self.down:
            raise NexHealthUnavailableError("NexHealth could not be reached")
        if appointment_id not in self.rows:
            raise NexHealthNotFoundError("Appointment not found")
        return self.rows[appointment_id]

    async def update_appointment(self, appointment_id, appt):
        if self.updates_lost:
            raise NexHealthUnavailableError("NexHealth could not be reached")
        self.updates.append((appointment_id, appt))
        if appointment_id in self.rows:  # NexHealth shows what it took
            self.rows[appointment_id] = {**self.rows[appointment_id], **appt}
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
        self.started = None  # when the visit started, once it has (visit_started)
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
        before = None
        if action == "updated":
            # The appointment as the system showed it just before (AppointmentService.book reads it).
            before = PracticeAppointment(
                appointment_id=OLD, patient_id=548955094, chair=328984,
                start=datetime.strptime(self.appointment.start_time, "%Y-%m-%d %H:%M:%S"),
                end=datetime.strptime(self.appointment.end_time, "%Y-%m-%d %H:%M:%S"), status=self.appointment.status,
                completed=False, changed_at=None, read_at=None)
            # As the clinic line does once the system took it (AppointmentService._take_change).
            self.appointment.status = status
            self.appointment.start_time = f"{start:%Y-%m-%d %H:%M:%S}"
            self.appointment.end_time = f"{start + timedelta(minutes=30):%Y-%m-%d %H:%M:%S}"
            await self.db.commit()
        return await practice_writes.expect(self.db, self.harbour, self.sync_log, action=action, apt_num=OLD, chair=328984,
                                            start=start, end=start + timedelta(minutes=30), status=status,
                                            sent_from=sent_from or _now(), logs=AppointmentSyncLogService(self.db),
                                            before=before)

    async def kept(self):
        return (await self.db.scalars(select(PracticeWriteAnswer))).all()

    async def next_sweep(self):
        """The sweep's next turn, minutes later: what it tried is due again (practice_writes.TRY_EVERY)."""
        await self.db.execute(update(PracticeWrite).where(PracticeWrite.turn_at.is_not(None))
                              .values(turn_at=_now() - practice_writes.TRY_EVERY - timedelta(seconds=1)))
        await self.db.commit()

    async def take(self, event_name, appointment, *, happened=None):
        body, headers = _signed(_message(event_name, appointment, happened=happened))
        return await installed_webhooks.take(self.db, body=body, headers=headers)

    async def shown(self):
        await self.db.refresh(self.sync_log)
        row = sync_log_service.serialize_key(self.sync_log, self.harbour)
        return row.status, row.status_label

    async def bells(self):
        return (await self.db.scalars(select(UserNotification).where(UserNotification.kind == practice_writes.BELL))).all()

    async def visit_started(self, write, *, minutes_ago=3):
        """The visit's time came, minutes ago: as FumiSync has it and, for a booking, as the dental
        system shows it too (a booking's time is the system's: practice_writes._follows)."""
        at = _now() - timedelta(minutes=minutes_ago)
        await self.db.execute(update(PracticeWrite).where(PracticeWrite.id == write.id).values(starts_at=at))
        await self.db.commit()
        if write.kind == practice_writes.CREATE:
            self.started = at
            for row in self.client.rows.values():
                row.update(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)))

    def row(self, **fields):
        start = self.started or self.visit.replace(tzinfo=timezone.utc)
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

    async def test_a_held_message_whose_location_is_linked_to_no_clinic_now_stays_held(self):
        # Review, 2026-12-16: replayed after its clinic was unlinked, it was "ignored", marked
        # recovered, and its content removed: our team was told it was fine, and it was lost.
        self.assertEqual(await self.take("appointment_updated.failed", {"start_time": "2026-12-20T15:00:00.000Z"}),
                         "held")
        [row] = await self.held()
        self.install.location_id = LOCATION + 1  # the clinic linked to another location since
        await self.db.commit()
        outcome = await quarantine.replay(self.db, row.id, quarantine.Whose(self.harbour.id), by="Funmi")
        self.assertEqual(outcome, "not now: no clinic of ours is linked to the practice location it names now")
        [row] = await self.held()
        self.assertEqual(row.state, "held")
        self.assertIsNotNone(row.payload)  # kept for our team

    async def test_a_replay_its_intake_says_nothing_of_stays_held(self):
        # Only an intake that put it in the line, or said what became of it, recovers a row.
        self.assertEqual(await self.take("appointment_updated.failed", {"start_time": "2026-12-20T15:00:00.000Z"}),
                         "held")
        [row] = await self.held()

        async def silent(db, body, *, replay=None):
            await db.commit()
            return "ignored"

        with patch.object(installed_webhooks, "route", silent):
            outcome = await quarantine.replay(self.db, row.id, quarantine.Whose(self.harbour.id), by="Funmi")
        self.assertEqual(outcome, "not now: the intake did not say what became of it")
        [row] = await self.held()
        self.assertEqual(row.state, "held")
        self.assertIsNotNone(row.payload)

    async def test_a_replay_its_intake_settled_is_recovered(self):
        self.assertEqual(await self.take("appointment_updated.failed", {"start_time": "2026-12-20T15:00:00.000Z"}),
                         "held")
        [row] = await self.held()

        async def answered(db, body, *, replay=None):
            await db.commit()
            quarantine.handled(replay, "the dental system's word on a change FumiSync sent: earlier")
            return "earlier"

        with patch.object(installed_webhooks, "route", answered):
            outcome = await quarantine.replay(self.db, row.id, quarantine.Whose(self.harbour.id), by="Funmi")
        self.assertEqual(outcome, "recovered")
        [row] = await self.held()
        self.assertEqual((row.state, row.payload), ("recovered", None))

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
        write = await self.sent(sent_from=_now() - timedelta(minutes=15))
        await self.take("appointment_insertion.failed", self.row(), happened=_now() - timedelta(minutes=12))
        self.client.rows[OLD] = self.row()
        self.client.lose_answer = when
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.client.lose_answer = None
        for _ in range(2):  # before the dental system is read for it, nothing more is sent
            await self.next_sweep()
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
        await self.next_sweep()
        self.client.rows[NEW] = {**self.row(), "id": NEW}  # in NexHealth, not written into the dental system yet
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)  # its id came from the journal, not a new booking
        await self.db.refresh(write)
        await self.db.refresh(self.appointment)
        # Its word may have come and gone: read again until it is known.
        self.assertEqual((write.state, write.apt_num, write.resends, self.appointment.AptNum), ("check", NEW, 1, NEW))
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        await self.db.refresh(operation)
        self.assertEqual(operation.state, "applied")

    async def found(self, operation, *, tried_ago: timedelta):
        """The stuck-operations check finds the booking sent again, on a try `tried_ago`."""
        operation.created_at = _now() - tried_ago
        await self.db.commit()
        visit = ChairBooking(NEW, 548955094, self.visit, self.visit + timedelta(minutes=30))
        finding = created_appointment_finding([visit], stored_request(operation), tried_ago)
        await reconciliation_service.resolve(self.db, operation.id, happened=True, resolved_by="automatic check",
                                             note=finding.evidence, fields=finding.fields)
        await self.next_sweep()

    async def test_a_booking_found_by_the_check_takes_the_word_that_came_before(self):
        # Review, 2026-12-16: NexHealth wrote the booking sent again, and said so, before the check
        # found it. Only words since the try that found it were looked at: Pending though written.
        write, operation = await self.resent_with_lost_answer("after")
        written = {**self.row(foreign_id="5521"), "id": NEW}
        await self.take("appointment_insertion.complete", written, happened=_now() - timedelta(minutes=8))
        self.assertEqual(len(await self.kept()), 1)  # no write had its id yet
        await self.found(operation, tried_ago=timedelta(minutes=10))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num), ("written", NEW))
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(await self.kept(), [])

    async def test_a_booking_found_after_its_word_was_let_go_is_read_for_its_foreign_id(self):
        write, operation = await self.resent_with_lost_answer("after")
        self.client.rows[NEW] = {**self.row(foreign_id="5521"), "id": NEW}  # written; its word kept an hour, gone
        await self.found(operation, tried_ago=timedelta(hours=2))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_booking_found_at_once_still_waits_for_its_word(self):
        write, operation = await self.resent_with_lost_answer("after")
        self.client.rows[NEW] = {**self.row(), "id": NEW}  # not written into the dental system yet
        await self.found(operation, tried_ago=timedelta(minutes=10))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("pending", "Pending"))

    async def test_a_booking_missing_its_dentist_is_never_cancelled(self):
        # Review, 2026-12-16: it was cancelled before the booking to send again was checked, which
        # then could not be made: the patient's visit was gone from both.
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row(provider_id=None)
        with self.assertLogs("app.services.practice_writes", "WARNING"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual((self.client.updates, self.client.created), ([], []))
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("missing the patient, dentist, chair or a time with a length", self.sync_log.reason)
        self.assertIn("Nothing was cancelled", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_a_booking_cancelled_but_not_sent_again_is_booked_from_what_was_saved(self):
        # Review, 2026-12-16: a stop between the cancel and the booking left nothing to book it
        # from once the system no longer showed the cancelled one.
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row()
        with patch.object(practice_writes.ExternalOperations, "execute", AsyncMock(side_effect=RuntimeError("stopped"))), \
                self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual(self.client.updates, [(OLD, {"cancelled": True})])
        await self.db.refresh(write)
        self.assertEqual(write.state, "resend")
        self.assertIn(practice_writes.REBOOK, write.sent)
        self.assertNotIn("Cleaning", json.dumps(write.sent))  # saved encrypted: it holds the note
        del self.client.rows[OLD]  # the system dropped the cancelled booking
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.updates), 1)  # not cancelled twice
        self.assertEqual(self.client.created, [{"patient_id": 548955094, "provider_id": 544055329,
                                                "operatory_id": 328984, "start_time": self.row()["start_time"],
                                                "end_time": self.row()["end_time"], "note": "Cleaning"}])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num, write.resends), ("pending", NEW, 1))
        self.assertNotIn(practice_writes.REBOOK, write.sent)

    async def test_an_answer_about_another_appointment_sends_nothing(self):
        # Review, 2026-12-16: NexHealth answering a read with another appointment had one cancelled
        # and the other's patient booked. The read must be the one asked for, or nothing is sent.
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.location_id = LOCATION
        for wrong in ({"id": OLD + 5, "patient_id": 548955000}, {"patient_id": 548955000},
                      {"location_id": LOCATION + 1}):
            self.client.rows[OLD] = self.row(**wrong)
            with self.assertLogs("app.services.practice_writes", "ERROR"):
                self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
            self.assertEqual((self.client.updates, self.client.created), ([], []))
            self.assertEqual(await self.shown(), ("pending", "Pending"))  # asked again next turn
            await self.next_sweep()
        self.client.rows[OLD] = self.row(location_id=LOCATION)  # its own, at last
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(self.client.created[0]["patient_id"], 548955094)
        await self.db.refresh(write)
        self.assertEqual(write.apt_num, NEW)

    async def test_an_answer_about_another_appointment_past_the_visit_is_read_again_until_known(self):
        # Review, 2026-12-16: past the visit's time, an answer that said nothing of the booking
        # failed it, though whether the dental system had it was not known.
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        await self.visit_started(write)
        self.client.rows[OLD] = self.row(id=OLD + 5)
        with self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "check")
        self.assertEqual((await self.shown(), await self.bells()), (("pending", "Pending"), []))
        self.client.rows[OLD] = self.row()  # its own, not written
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("before the visit's time", self.sync_log.reason)
        self.assertEqual(self.client.created, [])

    async def test_a_booking_written_before_its_visit_is_never_failed_at_its_time(self):
        # Review, 2026-12-16: written, and NexHealth said so, but the check found it after the visit
        # had started, and the visit's time was looked at first: Failed though it is there.
        write, operation = await self.resent_with_lost_answer("after")
        written = {**self.row(foreign_id="5521"), "id": NEW}
        await self.take("appointment_insertion.complete", written, happened=_now() - timedelta(minutes=8))
        await self.visit_started(write)
        await self.found(operation, tried_ago=timedelta(minutes=10))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(await self.bells(), [])

    async def test_a_booking_whose_answer_was_lost_waits_for_the_check_even_past_its_visit(self):
        write, operation = await self.resent_with_lost_answer("after")
        await self.visit_started(write)
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual(await self.shown(), ("pending", "Pending"))  # the check settles it first
        await reconciliation_service.resolve(self.db, operation.id, happened=False, resolved_by="automatic check")
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)  # nothing new is sent once the visit has started
        self.assertEqual(await self.shown(), ("failed", "Failed"))

    async def test_a_booking_found_but_not_read_is_read_again_until_known(self):
        # Review, 2026-12-16: one whose read failed, its word gone, stayed Pending for good.
        write, operation = await self.resent_with_lost_answer("after")
        await self.found(operation, tried_ago=timedelta(hours=2))
        self.client.down = True
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num), ("check", NEW))
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.client.down = False
        self.client.rows[NEW] = {**self.row(foreign_id="5521"), "id": NEW}
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)  # not before its time
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_booking_read_again_is_settled_by_its_word_or_its_visit(self):
        write, operation = await self.resent_with_lost_answer("after")
        await self.found(operation, tried_ago=timedelta(hours=2))
        self.client.rows[NEW] = {**self.row(), "id": NEW}  # not written yet
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual(write.state, "check")
        await self.visit_started(write)
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("before the visit's time", self.sync_log.reason)
        # Written after all: its word still settles it.
        await self.take("appointment_insertion.complete", {**self.row(foreign_id="5521"), "id": NEW})
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_booking_cancelled_outside_fumisync_is_never_booked_again(self):
        # Review, 2026-12-16: a booking cancelled in the system, not by FumiSync, was taken for
        # FumiSync's own cancel, and booked again.
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row(cancelled=True)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual((self.client.updates, self.client.created), ([], []))
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("cancelled, not by FumiSync", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_a_booking_whose_cancel_fumisync_took_stands_cancelled(self):
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row(cancelled=True)
        self.appointment.status = "Broken"  # the clinic line took the cancel: the CRM shows it
        await self.db.commit()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual((self.client.updates, self.client.created), ([], []))
        await self.db.refresh(write)
        await self.db.refresh(self.sync_log)
        self.assertEqual((write.answer, self.sync_log.operation), (practice_writes.SUPERSEDED, "superseded"))
        self.assertIn("was cancelled in Dentrix after this booking was sent", self.sync_log.reason)
        self.assertEqual(await self.bells(), [])

    async def test_a_booking_with_no_length_or_no_real_dentist_is_never_cancelled(self):
        # Review, 2026-12-16: only missing fields were refused; no length, or a dentist that is not
        # a record number, still had the booking cancelled first.
        for wrong in ({"end_time": self.row()["start_time"]}, {"provider_id": "abc"}, {"provider_id": 0}):
            await self.sent()
            await self.take("appointment_insertion.failed", self.row())
            self.client.rows[OLD] = self.row(**wrong)
            with self.assertLogs("app.services.practice_writes", "WARNING"):
                self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
            self.assertEqual((self.client.updates, self.client.created), ([], []), wrong)
            self.assertEqual(await self.shown(), ("failed", "Failed"))

    async def test_a_timeout_then_a_confirmation_kept_before_the_booking_was_saved_is_synced(self):
        # Review, 2026-12-16: both words came before FumiSync saved the booking; the timeout failed
        # it, and the confirmation after it was thrown away. Come later, it would have been Synced.
        await self.take("appointment_insertion.timed_out", self.row())
        await self.take("appointment_insertion.complete", self.row(foreign_id="5521"))
        self.assertEqual(len(await self.kept()), 2)
        await self.sent(sent_from=_now() - timedelta(seconds=5))
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(await self.kept(), [])

    async def test_a_confirmation_naming_another_patient_settles_nothing(self):
        # Review, 2026-12-16: a confirmation for the right appointment but another patient was taken.
        await self.sent()
        with self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual(await self.take("appointment_insertion.complete",
                                             self.row(foreign_id="5521", patient_id=548955000)), "not_its_patient")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(await self.take("appointment_insertion.complete", self.row(foreign_id="5521")), "written")

    async def test_a_kept_confirmation_naming_another_patient_settles_nothing(self):
        await self.take("appointment_insertion.complete", self.row(foreign_id="5521", patient_id=548955000))
        with self.assertLogs("app.services.practice_writes", "ERROR"):
            await self.sent(sent_from=_now() - timedelta(seconds=5))
        self.assertEqual(await self.shown(), ("pending", "Pending"))

    async def test_a_cancel_that_never_reached_the_system_is_not_taken_for_fumisyncs(self):
        # Review, 2026-12-16: the booking to send again was saved, FumiSync's cancel never reached
        # NexHealth, the front desk cancelled it meanwhile, and it was booked again as if the cancel
        # had been FumiSync's.
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row()
        self.client.updates_lost = True
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.sent[practice_writes.CANCEL], practice_writes.ASKED)
        self.client.updates_lost = False
        self.client.rows[OLD] = self.row(cancelled=True)  # cancelled meanwhile: by whom, not known
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual((self.client.updates, self.client.created), ([], []))
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("cannot tell whether that cancel was its own", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_a_cancel_that_never_reached_the_system_is_sent_again_while_it_is_not_cancelled(self):
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row()
        self.client.updates_lost = True
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        self.client.updates_lost = False
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [(OLD, {"cancelled": True})])
        self.assertEqual(len(self.client.created), 1)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num), ("pending", NEW))
        self.assertNotIn(practice_writes.CANCEL, write.sent)  # the old booking's, not the new one's

    async def test_a_booking_whose_word_never_came_is_read_for_it(self):
        # Review, 2026-12-16: written, its word lost on the way: Pending for good.
        write = await self.sent(sent_from=_now() - timedelta(minutes=20))
        self.client.rows[OLD] = self.row(foreign_id="5521")
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)  # its word may come
        self.assertFalse(await practice_writes.any_due(self.db))
        await self.db.execute(update(PracticeWrite).where(PracticeWrite.id == write.id)
                              .values(sent_at=_now() - practice_writes.VERIFY_AFTER - timedelta(minutes=1)))
        await self.db.commit()
        self.assertTrue(await practice_writes.any_due(self.db))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_booking_whose_word_never_came_is_read_less_often_and_failed_at_its_time(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=4))
        self.client.rows[OLD] = self.row()  # not written yet: the server may be off
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "check")
        due = practice_writes._utc(write.turn_at) + practice_writes.TRY_EVERY - _now()
        self.assertAlmostEqual(due.total_seconds(), timedelta(hours=2).total_seconds(), delta=60)  # half its wait
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        await self.visit_started(write)
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("before the visit's time", self.sync_log.reason)

    async def test_an_appointment_missing_for_a_moment_is_not_gone(self):
        # Review, 2026-12-16: one read saying it was not there failed it for good.
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)  # not there
        await self.db.refresh(write)
        self.assertIn(practice_writes.MISSING, write.sent)
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.client.rows[OLD] = self.row(foreign_id="5521")  # there after all
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_an_appointment_missing_for_long_is_gone(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        await self.db.refresh(write)
        long_ago = _now() - practice_writes.GONE_AFTER - timedelta(minutes=1)
        write.sent = {**write.sent, practice_writes.MISSING: practice_writes.utc_text(long_ago)}
        await self.db.commit()
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("no longer has this booking", self.sync_log.reason)

    async def test_a_booking_sent_again_found_not_made_is_sent_again(self):
        write, operation = await self.resent_with_lost_answer("before")
        self.assertEqual(self.client.created, [])
        await reconciliation_service.resolve(self.db, operation.id, happened=False, resolved_by="automatic check")
        await self.next_sweep()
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
            self.assertEqual(await practice_writes.resend_due(self.db),
                             {"clinics": 1, "settled": 0, "busy": 1, "later": 0})
        self.assertEqual(self.client.created, [])


class BookAgainTests(WebhookTestCase):
    """Review, 2026-12-16: booking again only what the system shows now, only once FumiSync's cancel
    is confirmed, and taking the new booking's id only from an answer about its own patient."""

    async def failed(self):
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row()
        return write

    async def test_a_booking_moved_before_fumisyncs_cancel_was_confirmed_is_booked_where_it_was_moved(self):
        # The first try saved what to book and asked for the cancel, which never reached NexHealth;
        # the booking was moved meanwhile. The old time was booked over the move.
        write = await self.failed()
        self.client.updates_lost = True
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.client.updates_lost = False
        moved = self.visit.replace(tzinfo=timezone.utc) + timedelta(hours=3)
        self.client.rows[OLD] = self.row(start_time=_iso(moved), end_time=_iso(moved + timedelta(minutes=30)))
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [(OLD, {"cancelled": True})])
        [again] = self.client.created
        self.assertEqual((again["start_time"], again["end_time"]),
                         (_iso(moved), _iso(moved + timedelta(minutes=30))))
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num), ("pending", NEW))

    async def test_a_cancel_answered_not_cancelled_books_nothing_again(self):
        await self.failed()

        async def not_cancelled(appointment_id, appt):
            self.client.updates.append((appointment_id, appt))
            return {**self.row(), "cancelled": False}
        self.client.update_appointment = not_cancelled
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("would not cancel it", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_a_cancel_refused_books_nothing_again(self):
        await self.failed()
        self.client.update_appointment = AsyncMock(side_effect=practice_writes.RequestRefused("not allowed"))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        self.assertIn("would not cancel it", self.sync_log.reason)

    def answers_without_saying(self, *, done: bool):
        async def silent(appointment_id, appt):
            self.client.rows[OLD] = self.row(cancelled=done)
            return {"id": appointment_id}  # it does not say whether it is cancelled
        self.client.update_appointment = silent

    async def test_a_cancel_whose_answer_does_not_say_is_read_and_booked_again_once_cancelled(self):
        await self.failed()
        self.answers_without_saying(done=True)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(await self.shown(), ("pending", "Pending"))

    async def test_a_cancel_whose_answer_does_not_say_and_is_not_done_books_nothing_again(self):
        await self.failed()
        self.answers_without_saying(done=False)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("would not cancel it", self.sync_log.reason)

    async def test_a_cancel_not_known_to_be_done_books_nothing_this_turn(self):
        write = await self.failed()

        async def silent_then_gone(appointment_id, appt):
            self.client.down = True  # and the read after it cannot reach NexHealth
            return {"id": appointment_id}
        self.client.update_appointment = silent_then_gone
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.sent[practice_writes.CANCEL]), ("resend", practice_writes.ASKED))

    async def test_an_answer_about_another_patient_or_location_is_never_linked(self):
        # NexHealth's answer to the booking sent again named another patient: its id was linked as
        # this patient's new booking.
        self.client.location_id = LOCATION
        create = self.client.create_appointment
        moved = _iso(self.visit.replace(tzinfo=timezone.utc) + timedelta(hours=1))
        for wrong in ({"patient_id": 548955000}, {"location_id": LOCATION + 1}, {"operatory_id": 328985},
                      {"provider_id": 544055000}, {"start_time": moved}, {"cancelled": True}):
            write = await self.failed()

            async def answered_with(appt, wrong=wrong):
                return {**await create(appt), **wrong}
            self.client.create_appointment = answered_with
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
            await self.db.refresh(write)
            await self.db.refresh(self.appointment)
            self.assertEqual((write.state, write.apt_num, self.appointment.AptNum), ("resend", OLD, OLD), wrong)
            operation = await self.db.scalar(select(ExternalOperation).where(ExternalOperation.resource_id == write.id))
            self.assertEqual(operation.state, "uncertain")  # it may have booked: the check reads the system
            sent = len(self.client.created)
            await self.next_sweep()
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
            self.assertEqual(len(self.client.created), sent)  # nothing more until then


    async def stopped_after_the_cancel(self):
        """FumiSync's cancel went through, and the sweep stopped before booking it again."""
        write = await self.failed()
        with patch.object(practice_writes.ExternalOperations, "execute", AsyncMock(side_effect=RuntimeError("stopped"))), \
                self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.sent[practice_writes.CANCEL], practice_writes.CONFIRMED)
        self.client.rows[OLD] = self.row(cancelled=True)
        await self.next_sweep()
        return write

    async def test_fumisyncs_own_cancel_never_reaches_the_crm(self):
        # Review, 2026-12-16: the cancel FumiSync made to book again came back from NexHealth, and
        # the clinic line took it as the appointment cancelled.
        write = await self.stopped_after_the_cancel()
        cancelled = PracticeChange(appointment_id=OLD, status="Broken")
        self.assertTrue(await practice_writes.cancelled_to_book_again(self.db, self.harbour, cancelled))
        self.assertFalse(await crm_appointment_service.worth_queueing(self.db, self.harbour, cancelled))
        gone = PracticeChange(appointment_id=OLD, deleted=True)
        self.assertTrue(await practice_writes.cancelled_to_book_again(self.db, self.harbour, gone))
        moved = PracticeChange(appointment_id=OLD, status="Scheduled")  # a move is the clinic's own
        self.assertFalse(await practice_writes.cancelled_to_book_again(self.db, self.harbour, moved))
        # Booked again: any change of the booking it replaced is FumiSync's.
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertTrue(await practice_writes.cancelled_to_book_again(self.db, self.harbour, moved))
        self.assertFalse(await practice_writes.cancelled_to_book_again(
            self.db, self.harbour, PracticeChange(appointment_id=NEW, status="Broken")))

    async def test_fumisyncs_own_cancel_already_in_the_line_is_closed_when_its_turn_comes(self):
        # One that joined the line before (or a change read again then, showing it cancelled).
        await self.stopped_after_the_cancel()
        from app.integrations.practice.nexhealth.adapter import as_event
        from app.security.encryption import encrypt_json_secret
        from app.services import clinic_line
        event = InboundEvent(id=uuid4(), clinic_id=self.harbour.id, origin="practice", crm_type=self.harbour.crm_type,
                             event_id=f"practice:{OLD}", processing_status="processing",
                             payload=encrypt_json_secret(as_event(self.row(cancelled=True), timezone.utc)))
        self.db.add(event)
        await self.db.commit()
        never = AsyncMock(side_effect=AssertionError("the CRM was asked"))
        with patch.object(clinic_line, "crm_account_for", lambda clinic: object()), \
                patch.object(clinic_line, "CrmAppointmentService", never):
            outcome = await clinic_line._apply_practice_event(
                self.db, AppointmentSyncLogService(self.db), self.harbour, event, None, self.system, first_try=True)
        self.assertEqual((outcome, event.processing_status), ("superseded", "superseded"))
        never.assert_not_called()

    async def test_a_cancel_taken_since_fumisyncs_own_cancel_stands(self):
        # Review, 2026-12-16: FumiSync's cancel confirmed, the sweep stopped, the appointment was
        # then cancelled in the dental system, and the sweep booked it again over that.
        write = await self.stopped_after_the_cancel()
        self.appointment.status = "Broken"  # the clinic line took a cancel made in the dental system
        await self.db.commit()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.answer), ("written", practice_writes.SUPERSEDED))
        self.assertEqual(await self.bells(), [])

    async def test_without_a_newer_cancel_fumisyncs_own_is_booked_again(self):
        write = await self.stopped_after_the_cancel()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num), ("pending", NEW))

    async def test_a_booking_booked_where_it_was_moved_takes_its_time_and_the_line_follows(self):
        # Review, 2026-12-16: booked again at 1 PM where it had been moved, it kept 10 AM as the
        # time it had to be written by, and was failed at 11.
        write = await self.failed()
        moved = self.visit.replace(tzinfo=timezone.utc) + timedelta(hours=3)
        self.client.rows[OLD] = self.row(start_time=_iso(moved), end_time=_iso(moved + timedelta(minutes=30)))
        line = AsyncMock(return_value={"queued": 1})
        with patch.object(practice_webhook_service, "accept_practice_changes", line):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual(practice_writes._utc(write.starts_at), moved)
        self.assertEqual((write.sent["start"], write.sent["end"]),
                         (practice_writes.utc_text(moved), practice_writes.utc_text(moved + timedelta(minutes=30))))
        # The clinic's line takes the new booking as the dental system's change: the CRM follows.
        [event] = line.await_args.kwargs["events"]
        self.assertEqual((event["appointment"]["id"], event["appointment"]["start_time"]), (NEW, _iso(moved)))
        # An hour past the old visit's time, its word not come: read, not failed (its own is hours away).
        self.client.rows[NEW] = {**self.row(start_time=_iso(moved), end_time=_iso(moved + timedelta(minutes=30))),
                                 "id": NEW}
        an_hour_past_the_old_time = self.visit.replace(tzinfo=timezone.utc) + timedelta(hours=1)
        with patch.object(practice_writes, "_now", lambda: an_hour_past_the_old_time):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "check")
        self.assertEqual((await self.shown(), await self.bells()), (("pending", "Pending"), []))

    async def test_a_booking_booked_where_it_was_anyway_is_not_handed_to_the_line(self):
        await self.failed()
        line = AsyncMock(return_value={"queued": 1})
        with patch.object(practice_webhook_service, "accept_practice_changes", line):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        line.assert_not_awaited()


    # ---- Review, 2026-12-17: whose cancel it is.

    async def line_takes(self, row):
        """The clinic line's turn for a change the dental system sent, as its message said it (a
        first try): (what came of it, what the CRM was given). The system can be read, as the
        adapter reads it."""
        from app.integrations.practice.nexhealth.adapter import as_event
        from app.security.encryption import encrypt_json_secret
        from app.services import clinic_line
        client, given = self.client, []

        async def appointment(appointment_id):
            try:
                shown = await client.appointment(appointment_id)
            except NexHealthNotFoundError:
                return None
            start = practice_writes._moment(shown["start_time"]).replace(tzinfo=None)
            return PracticeAppointment(
                appointment_id=appointment_id, patient_id=shown["patient_id"], chair=shown["operatory_id"],
                start=start, end=start + timedelta(minutes=30), status="Broken" if shown["cancelled"] else "Scheduled",
                completed=False, changed_at=None, read_at=None)

        class Crm:
            def __init__(self, *args, **kwargs):
                pass

            async def apply(self, change, *, received_at):
                given.append(change)
                return Namespace(action="updated", reason="", appointment_id=None, pat_id=None)

        system = type("System", (), {"client": client, "name": "Dentrix", "appointment": staticmethod(appointment)})()
        event = InboundEvent(id=uuid4(), clinic_id=self.harbour.id, origin="practice", crm_type=self.harbour.crm_type,
                             event_id=f"practice:{OLD}", processing_status="processing",
                             payload=encrypt_json_secret(as_event(row, timezone.utc)))
        self.db.add(event)
        await self.db.commit()
        with patch.object(clinic_line, "crm_account_for", lambda clinic: object()), \
                patch.object(clinic_line, "CrmAppointmentService", Crm):
            outcome = await clinic_line._apply_practice_event(
                self.db, AppointmentSyncLogService(self.db), self.harbour, event, None, system, first_try=True)
        return outcome, [change.status for change in given]

    async def test_a_cancel_only_asked_for_never_hides_a_cancel_made_there(self):
        # FumiSync's cancel was asked for and never answered; the front desk then cancelled the
        # appointment. It was taken for FumiSync's own, and the CRM kept the visit on.
        write = await self.failed()
        self.client.updates_lost = True
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.client.updates_lost = False
        await self.db.refresh(write)
        self.assertEqual(write.sent[practice_writes.CANCEL], practice_writes.ASKED)
        cancelled, gone = PracticeChange(appointment_id=OLD, status="Broken"), PracticeChange(appointment_id=OLD, deleted=True)
        for change in (cancelled, gone):
            self.assertFalse(await practice_writes.cancelled_to_book_again(self.db, self.harbour, change))
        self.assertTrue(await crm_appointment_service.worth_queueing(self.db, self.harbour, gone))
        self.client.rows[OLD] = self.row(cancelled=True)
        self.assertEqual(await self.line_takes(self.row(cancelled=True)), ("processed", ["Broken"]))
        # Recovery stops (whose cancel it was cannot be told), and the cancel is no more hidden after.
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        for change in (cancelled, gone):
            self.assertFalse(await practice_writes.cancelled_to_book_again(self.db, self.harbour, change))

    async def test_a_cancel_that_never_left_fumisync_is_not_noted_as_asked(self):
        # No connection could be opened: the system cannot have cancelled anything. Noted as asked,
        # a cancel made there afterwards could not be told from FumiSync's own.
        write = await self.failed()
        self.client.update_appointment = AsyncMock(side_effect=NexHealthNotReachedError("no connection"))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual(write.state, "resend")
        self.assertNotIn(practice_writes.CANCEL, write.sent)
        self.client.rows[OLD] = self.row(cancelled=True)  # cancelled there since: not by FumiSync, for sure
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        self.assertIn("cancelled, not by FumiSync", self.sync_log.reason)

    async def test_a_cancel_that_never_left_keeps_an_earlier_one_that_may_have(self):
        write = await self.failed()
        self.client.updates_lost = True  # sent, its answer lost: it may have reached the system
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.client.updates_lost = False
        self.client.update_appointment = AsyncMock(side_effect=NexHealthNotReachedError("no connection"))
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.sent[practice_writes.CANCEL]), ("resend", practice_writes.ASKED))

    async def test_a_booking_made_active_again_after_fumisyncs_cancel_is_never_cancelled_or_booked_over(self):
        # FumiSync's cancel was confirmed and the sweep stopped; the appointment was then made
        # active again and moved three hours later. The sweep cancelled it a second time and
        # booked it at its old time.
        write = await self.stopped_after_the_cancel()
        moved = self.visit.replace(tzinfo=timezone.utc) + timedelta(hours=3)
        self.client.rows[OLD] = self.row(start_time=_iso(moved), end_time=_iso(moved + timedelta(minutes=30)))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [(OLD, {"cancelled": True})])  # the one before, no second
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num, write.sent[practice_writes.CANCEL]),
                         ("failed", OLD, practice_writes.UNDONE))
        self.assertNotIn(practice_writes.REBOOK, write.sent)
        self.assertEqual(practice_writes._utc(write.starts_at), moved)  # the bell names the visit as it is now
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("made active again in Dentrix", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)
        # A cancel of it from here on is the clinic's.
        gone = PracticeChange(appointment_id=OLD, deleted=True)
        self.assertFalse(await practice_writes.cancelled_to_book_again(self.db, self.harbour, gone))
        self.assertTrue(await crm_appointment_service.worth_queueing(self.db, self.harbour, gone))
        # And the clinic's server writing it after all is its own word again: Synced.
        written = self.row(foreign_id="5521", start_time=_iso(moved), end_time=_iso(moved + timedelta(minutes=30)))
        self.assertEqual(await self.take("appointment_insertion.complete", written), "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_booking_made_active_again_and_written_is_synced_and_its_next_cancel_is_the_clinics(self):
        # Found in the dental system after all, FumiSync's cancel stayed noted as its own, and a
        # cancel the front desk made later never reached the CRM.
        write = await self.stopped_after_the_cancel()
        self.client.rows[OLD] = self.row(foreign_id="5521")
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.sent[practice_writes.CANCEL]), ("written", practice_writes.UNDONE))
        self.assertNotIn(practice_writes.REBOOK, write.sent)
        self.assertEqual((await self.shown(), await self.bells()), (("processed", "Synced"), []))
        for change in (PracticeChange(appointment_id=OLD, status="Broken"), PracticeChange(appointment_id=OLD, deleted=True)):
            self.assertFalse(await practice_writes.cancelled_to_book_again(self.db, self.harbour, change))

    async def test_fumisyncs_own_cancel_come_late_is_read_before_it_is_taken(self):
        # The message of FumiSync's own cancel, sent again by NexHealth after the booking was made
        # active again, reads as a cancel made since: the line goes by what the system shows now.
        await self.stopped_after_the_cancel()
        self.client.rows[OLD] = self.row(foreign_id="5521")
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        late = PracticeChange(appointment_id=OLD, status="Broken")
        self.assertTrue(await practice_writes.cancel_to_read_first(self.db, self.harbour, late))
        self.assertFalse(await practice_writes.cancel_to_read_first(
            self.db, self.harbour, PracticeChange(appointment_id=OLD, status="Scheduled")))
        self.assertEqual(await self.line_takes(self.row(cancelled=True)), ("processed", ["Scheduled"]))
        # Cancelled there since: the clinic's, and the CRM is told.
        self.client.rows[OLD] = self.row(foreign_id="5521", cancelled=True)
        self.assertEqual(await self.line_takes(self.row(cancelled=True)), ("processed", ["Broken"]))

    async def test_a_cancel_of_any_other_booking_is_taken_as_its_message_says(self):
        await self.failed()
        self.assertFalse(await practice_writes.cancel_to_read_first(
            self.db, self.harbour, PracticeChange(appointment_id=OLD, status="Broken")))
        self.client.down = True  # nothing is read for it
        self.assertEqual(await self.line_takes(self.row(cancelled=True)), ("processed", ["Broken"]))

    def cancel_answered_with(self, **wrong):
        async def answered(appointment_id, appt):
            self.client.updates.append((appointment_id, appt))
            return {**self.row(), "cancelled": True, **wrong}  # "cancelled", of another's appointment
        self.client.update_appointment = answered

    async def cancel_about_another_books_nothing(self, **wrong):
        write = await self.failed()
        self.cancel_answered_with(**wrong)
        with self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.sent[practice_writes.CANCEL]), ("resend", practice_writes.ASKED))
        # Asked again the next turn, and answered about the booking itself: booked again.
        del self.client.update_appointment
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)

    async def test_a_cancel_answered_with_another_patients_appointment_books_nothing(self):
        # Review, 2026-12-17: the right appointment id, "cancelled", and another patient's id was
        # taken as this booking cancelled, and the patient was booked again.
        await self.cancel_about_another_books_nothing(patient_id=548955000)

    async def test_a_cancel_answered_with_another_locations_appointment_books_nothing(self):
        self.client.location_id = LOCATION
        await self.cancel_about_another_books_nothing(location_id=LOCATION + 1)

    async def test_a_cancel_answered_without_a_patient_or_location_is_taken_as_before(self):
        await self.failed()

        async def bare(appointment_id, appt):
            self.client.rows[OLD] = self.row(cancelled=True)
            return {"id": appointment_id, "cancelled": True}
        self.client.update_appointment = bare
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)


class MovedThereTests(WebhookTestCase):
    """Review, 2026-12-17: a booking's visit is when the dental system shows it now. FumiSync went
    by the time it had sent: a booking moved earlier there was cancelled and booked again after
    its visit had ended, and one moved later was failed while its visit was still to come."""

    def shows(self, start, **fields):
        return self.row(start_time=_iso(start), end_time=_iso(start + timedelta(minutes=30)), **fields)

    async def failed(self):
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row()
        return write

    async def old_time_passed(self, write):
        """The time FumiSync sent the booking for has come; the dental system's own is not touched."""
        await self.db.execute(update(PracticeWrite).where(PracticeWrite.id == write.id)
                              .values(starts_at=_now() - timedelta(minutes=3)))
        await self.db.commit()

    async def test_a_booking_moved_earlier_whose_visit_has_ended_is_never_cancelled_or_booked_again(self):
        write = await self.failed()  # FumiSync has it two days ahead
        self.client.rows[OLD] = self.shows(_now() - timedelta(hours=1))  # moved there, and over
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual((self.client.updates, self.client.created), ([], []))
        await self.db.refresh(write)
        self.assertEqual(write.state, "failed")
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("before the visit's time", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_a_booking_moved_later_is_sent_again_though_its_old_time_has_passed(self):
        write = await self.failed()
        await self.old_time_passed(write)
        moved = (_now() + timedelta(hours=3)).replace(microsecond=0)
        self.client.rows[OLD] = self.shows(moved)
        with patch.object(practice_webhook_service, "accept_practice_changes", AsyncMock(return_value={"queued": 1})):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [(OLD, {"cancelled": True})])
        [again] = self.client.created
        self.assertEqual(again["start_time"], _iso(moved))
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num, practice_writes._utc(write.starts_at)), ("pending", NEW, moved))
        self.assertEqual((await self.shown(), await self.bells()), (("pending", "Pending"), []))

    async def test_a_booking_moved_later_is_not_failed_at_its_old_time_while_its_word_is_awaited(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        await self.old_time_passed(write)
        moved = (_now() + timedelta(hours=3)).replace(microsecond=0)
        self.client.rows[OLD] = self.shows(moved)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual((write.state, practice_writes._utc(write.starts_at)), ("check", moved))
        self.assertEqual((await self.shown(), await self.bells()), (("pending", "Pending"), []))

    async def test_a_booking_moved_earlier_and_never_written_is_failed_once_that_time_has_come(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))  # FumiSync has it two days ahead
        self.client.rows[OLD] = self.shows(_now() - timedelta(hours=1))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual(write.state, "failed")
        self.assertIn("before the visit's time", self.sync_log.reason)

    async def test_a_change_past_its_time_that_a_newer_change_replaced_fails_nobody(self):
        # A move FumiSync sent was not written; the front desk then moved the appointment later
        # still, and the clinic line took that. At the first move's time it was reported Failed.
        moved = self.visit + timedelta(hours=2)
        write = await self.sent(action="updated", start=moved, sent_from=_now() - timedelta(minutes=10))
        self.assertEqual(await self.take("appointment_updated.failed", self.row()), "resend")
        desk = self.visit + timedelta(hours=6)
        self.appointment.start_time = f"{desk:%Y-%m-%d %H:%M:%S}"
        self.appointment.end_time = f"{desk + timedelta(minutes=30):%Y-%m-%d %H:%M:%S}"
        await self.db.commit()
        await self.visit_started(write)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.answer), ("written", practice_writes.SUPERSEDED))
        self.assertEqual(await self.bells(), [])

    async def test_a_change_past_its_time_waits_for_a_newer_change_still_in_the_line(self):
        moved = self.visit + timedelta(hours=2)
        write = await self.sent(action="updated", start=moved, sent_from=_now() - timedelta(minutes=10))
        self.assertEqual(await self.take("appointment_updated.failed", self.row()), "resend")
        self.db.add(InboundEvent(id=uuid4(), clinic_id=self.harbour.id, origin="practice",
                                 crm_type=self.harbour.crm_type, event_id=f"practice:{OLD}", payload="{}",
                                 processing_status="queued"))
        await self.db.commit()
        await self.visit_started(write)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "resend")
        self.assertEqual(await self.bells(), [])

    async def test_nothing_is_booked_from_what_was_saved_once_its_time_has_come(self):
        # FumiSync's cancel confirmed, the sweep stopped, and it came back after the visit's time,
        # the cancelled booking showing another time by then.
        write = await self.failed()
        with patch.object(practice_writes.ExternalOperations, "execute", AsyncMock(side_effect=RuntimeError("stopped"))), \
                self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.next_sweep()
        visit = self.visit.replace(tzinfo=timezone.utc)
        self.client.rows[OLD] = self.shows(visit + timedelta(days=2), cancelled=True)
        with patch.object(practice_writes, "_now", lambda: visit + timedelta(hours=1)):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual(write.state, "failed")
        self.assertIn("before the visit's time", self.sync_log.reason)


class RaceTests(WebhookTestCase):
    """Review, 2026-12-16: NexHealth's word on a booking came, through the web server, while the
    worker was looking after the same booking: it was cancelled and booked again over the word, or
    sent back to CHECK. Each word is taken here in a session of its own, as the web server's."""

    async def answered_elsewhere(self, result="complete", **fields):
        async with async_sessionmaker(self.engine, expire_on_commit=False)() as other:
            clinic = await other.get(RegisteredClinics, self.harbour.id)
            return await practice_writes.booking_answered(other, clinic, result=result,
                                                          row=self.row(foreign_id="5521", **fields), at=_now())

    async def failed(self):
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        self.client.rows[OLD] = self.row()
        return write

    async def test_a_confirmation_while_the_booking_is_read_is_never_cancelled_over(self):
        write = await self.failed()
        read = self.client.appointment

        async def confirmed_meanwhile(appointment_id):
            row = await read(appointment_id)  # the answer from before it was written
            self.assertEqual(await self.answered_elsewhere(), "written")
            return row
        self.client.appointment = confirmed_meanwhile
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual((self.client.updates, self.client.created), ([], []))
        await self.db.refresh(write)
        self.assertEqual(write.state, "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_confirmation_while_the_booking_is_cancelled_waits_for_the_cancel(self):
        write = await self.failed()
        cancel = self.client.update_appointment

        async def confirmed_meanwhile(appointment_id, appt):
            self.assertEqual(await self.answered_elsewhere(), practice_writes.KEPT)
            return await cancel(appointment_id, appt)
        self.client.update_appointment = confirmed_meanwhile
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(len(self.client.created), 1)  # cancelled: booked again, once
        await self.db.refresh(write)
        self.assertEqual((write.state, write.apt_num), ("pending", NEW))
        self.assertEqual(await self.shown(), ("pending", "Pending"))  # one state, in the log too

    async def test_a_confirmation_while_a_cancel_is_refused_is_taken(self):
        write = await self.failed()

        async def refused_meanwhile(appointment_id, appt):
            self.assertEqual(await self.answered_elsewhere(), practice_writes.KEPT)
            raise practice_writes.RequestRefused("not allowed")
        self.client.update_appointment = refused_meanwhile
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual(write.state, "written")  # the booking stands, and was written
        self.assertEqual((await self.shown(), await self.bells()), (("processed", "Synced"), []))

    async def test_a_confirmation_while_a_cancel_that_never_left_was_asked_is_taken(self):
        # Review, 2026-12-17: kept while FumiSync asked for its cancel, which never left its server.
        write = await self.failed()

        async def never_left_meanwhile(appointment_id, appt):
            self.assertEqual(await self.answered_elsewhere(), practice_writes.KEPT)
            raise NexHealthNotReachedError("no connection")
        self.client.update_appointment = never_left_meanwhile
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual(self.client.created, [])
        await self.db.refresh(write)
        self.assertEqual(write.state, "written")
        self.assertEqual((await self.shown(), await self.bells()), (("processed", "Synced"), []))

    async def test_a_confirmation_while_the_booking_is_checked_is_never_undone(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        self.client.rows[OLD] = self.row()
        read = self.client.appointment

        async def confirmed_meanwhile(appointment_id):
            row = await read(appointment_id)
            self.assertEqual(await self.answered_elsewhere(), "written")
            return row
        self.client.appointment = confirmed_meanwhile
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))


class UnconfirmedTests(WebhookTestCase):
    """Review, 2026-12-16: a change whose word never came stayed Pending for good, and a booking
    NexHealth could not be read for at its visit's time was failed though it may have been written.
    What a read cannot tell is neither written nor failed: read until a day past the visit, then
    left to the clinic's team, and its word still settles it."""

    def shows(self, start, **fields):
        at = start.replace(tzinfo=timezone.utc)
        return self.row(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)), **fields)

    async def unsure_bells(self):
        return (await self.db.scalars(select(UserNotification).where(
            UserNotification.kind == practice_writes.UNSURE_BELL))).all()

    async def test_a_change_whose_word_never_came_is_read_and_failed_once_set_back_at_its_time(self):
        moved = self.visit + timedelta(hours=3)
        write = await self.sent(action="updated", start=moved, sent_from=_now() - timedelta(hours=2))
        self.client.rows[OLD] = self.shows(moved)  # NexHealth shows what it accepted
        self.assertTrue(await practice_writes.any_due(self.db))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "check")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.client.rows[OLD] = self.row()  # set back to as it was before
        await self.visit_started(write)
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("before the visit's time", self.sync_log.reason)
        self.assertEqual(self.client.updates, [])  # read, never sent

    async def test_a_change_shown_but_never_confirmed_is_left_to_the_team_and_its_word_still_counts(self):
        moved = self.visit + timedelta(hours=3)
        write = await self.sent(action="updated", start=moved, sent_from=_now() - timedelta(hours=2))
        self.client.rows[OLD] = self.shows(moved)
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        await self.visit_started(write, minutes_ago=60)
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)  # not known yet
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        await self.visit_started(write, minutes_ago=24 * 60 + 1)
        await self.next_sweep()
        with self.assertLogs("app.services.practice_writes", "WARNING"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual(write.state, "review")
        self.assertEqual(await self.shown(), ("pending", "Pending"))  # neither Synced nor Failed
        self.assertIn("could not confirm it either way", self.sync_log.reason)
        self.assertEqual((len(await self.unsure_bells()), await self.bells()), (2, []))
        self.assertFalse(await practice_writes.any_due(self.db))  # no more reads
        self.assertEqual(self.client.updates, [])
        self.assertEqual(await self.take("appointment_updated", self.shows(moved)), "taken")
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_change_taken_since_from_the_dental_system_stands(self):
        moved = self.visit + timedelta(hours=3)
        write = await self.sent(action="updated", start=moved, sent_from=_now() - timedelta(hours=2))
        self.appointment.start_time = f"{self.visit + timedelta(hours=5):%Y-%m-%d %H:%M:%S}"
        await self.db.commit()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.answer), ("written", practice_writes.SUPERSEDED))
        self.assertEqual(await self.bells(), [])

    async def test_a_booking_not_read_at_its_visit_is_never_failed_for_it(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        self.client.rows[OLD] = self.row()
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        await self.visit_started(write)
        self.client.down = True  # NexHealth out of reach at the visit's time
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "check")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(await self.bells(), [])
        self.client.down = False
        self.client.rows[OLD] = self.row(foreign_id="5521")  # it was written all along
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_booking_not_read_for_a_day_past_its_visit_is_left_to_the_team(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        self.client.down = True
        await self.visit_started(write, minutes_ago=24 * 60 + 1)
        with self.assertLogs("app.services.practice_writes", "WARNING"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual(write.state, "review")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        [bell, _] = await self.unsure_bells()
        self.assertIn("may not have reached Dentrix", bell.message)
        self.assertEqual(await self.bells(), [])
        self.assertEqual(await self.take("appointment_insertion.complete", self.row(foreign_id="5521")), "written")
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_booking_not_read_when_sent_again_past_its_visit_is_never_failed_for_it(self):
        # Review, 2026-12-16: the resend's own read, past the visit's time, failed it when NexHealth
        # could not be reached.
        write = await self.sent()
        await self.take("appointment_insertion.failed", self.row())
        await self.visit_started(write)
        self.client.down = True
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.db.refresh(write)
        self.assertEqual(write.state, "check")
        self.assertEqual((await self.shown(), await self.bells()), (("pending", "Pending"), []))
        self.client.down = False
        self.client.rows[OLD] = self.row(foreign_id="5521")  # NexHealth's support had run it again
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual((self.client.updates, self.client.created), ([], []))

    async def test_a_change_not_written_past_its_visit_needs_no_read_to_fail(self):
        # NexHealth said it did not write it, and takes nothing once the visit has started.
        moved = self.visit + timedelta(hours=3)
        write = await self.sent(action="updated", start=moved, sent_from=_now() - timedelta(minutes=10))
        self.assertEqual(await self.take("appointment_updated.failed", self.row()), "resend")
        await self.visit_started(write)
        self.client.down = True
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("before the visit's time", self.sync_log.reason)

    async def test_the_last_read_is_a_day_past_the_visit(self):
        write = await self.sent(sent_from=_now() - timedelta(days=3))
        self.client.down = True
        await self.visit_started(write, minutes_ago=23 * 60)
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        await self.db.refresh(write)
        due = practice_writes._utc(write.turn_at) + practice_writes.TRY_EVERY
        self.assertAlmostEqual((due - _now()).total_seconds(), timedelta(hours=1).total_seconds(), delta=60)

    async def test_a_switched_off_clinics_write_not_known_is_left_to_the_team_after_a_day(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        self.harbour.is_disabled = True
        await self.db.commit()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        await self.visit_started(write, minutes_ago=24 * 60 + 1)
        await self.next_sweep()
        with self.assertLogs("app.services.practice_writes", "WARNING"):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual(write.state, "review")

    async def test_a_booking_read_for_its_word_that_was_cancelled_since_stands_cancelled(self):
        write = await self.sent(sent_from=_now() - timedelta(hours=2))
        self.appointment.status = "Broken"  # the clinic line took a cancel from the dental system
        await self.db.commit()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertEqual((write.state, write.answer), ("written", practice_writes.SUPERSEDED))
        self.assertEqual(await self.bells(), [])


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


class OlderWordTests(WebhookTestCase):
    """Review, 2026-12-16: a newer change replaced an older one still waiting, and the older one's
    timeout came in the moments around the newer one being sent: dated after it began, within the
    clocks' difference, it failed the newer one. NexHealth's word names no write (its docs: no id
    ties a message to a change), so while an older word may still come, a failure is in doubt."""

    def shows(self, start):
        at = start.replace(tzinfo=timezone.utc)
        return self.row(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)))

    async def past_the_doubt(self):
        """The clocks' difference has passed since the doubt's resend (practice_writes.CLOCKS): an
        older write's word made before it would have come by now, so every word is the write's own."""
        await self.db.execute(update(PracticeWrite).where(PracticeWrite.doubt_until.is_not(None))
                              .values(doubt_until=_now() - timedelta(seconds=1)))
        await self.db.commit()

    async def two_changes(self, *, newer_start=None):
        earlier, later = self.visit + timedelta(hours=1), newer_start or self.visit + timedelta(hours=3)
        await self.sent(action="updated", start=earlier, sent_from=_now() - timedelta(seconds=20))
        newer = await self.sent(action="updated", start=later, sent_from=_now() - timedelta(seconds=10))
        return earlier, later, newer

    async def test_an_older_changes_timeout_never_fails_the_newer(self):
        earlier, later, newer = await self.two_changes()
        self.assertEqual(newer.older_unanswered, 1)  # the older one's word is still to come
        between = _now() - timedelta(seconds=15)  # after the older was sent, before the newer: either's
        self.assertEqual(await self.take("appointment_updated.timed_out", self.shows(earlier), happened=between),
                         "resend")
        self.assertEqual(await self.shown(), ("pending", "Pending"))  # not Failed
        self.assertEqual(await self.bells(), [])
        # The sweep sends it again, as it was, to be sure: not its one more try.
        self.client.rows[OLD] = self.shows(later)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [(OLD, {"start_time": newer.sent["start"], "end_time": newer.sent["end"],
                                                      "operatory_id": 328984})])
        await self.db.refresh(newer)
        self.assertEqual((newer.state, newer.resends, newer.older_unanswered), ("pending", 0, 0))
        self.assertIn("may not have written this change, so it was sent again to be sure", self.sync_log.reason)
        await self.take("appointment_updated", self.shows(later))  # its own word
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_failure_after_the_newer_was_sent_is_in_doubt_too(self):
        earlier, later, newer = await self.two_changes()
        self.assertEqual(await self.take("appointment_updated.failed", self.shows(later)), "resend")
        await self.db.refresh(newer)
        self.assertEqual((newer.state, newer.resends), ("resend", 0))
        self.assertEqual(await self.bells(), [])

    async def test_an_older_word_never_ends_the_doubt_the_resend_does(self):
        earlier, later = self.visit + timedelta(hours=1), self.visit + timedelta(hours=3)
        await self.sent(action="updated", start=earlier, sent_from=_now() - timedelta(minutes=10))
        newer = await self.sent(action="updated", start=later, sent_from=_now() - timedelta(minutes=1))
        five_minutes_ago = _now() - timedelta(minutes=5)  # dated before the newer was sent: the older's
        self.assertEqual(await self.take("appointment_updated.failed", self.shows(earlier), happened=five_minutes_ago),
                         "earlier")
        await self.db.refresh(newer)
        self.assertEqual(newer.older_unanswered, 1)  # a word names no write: whose it was is not known
        self.assertEqual(await self.take("appointment_updated.timed_out", self.shows(earlier)), "resend")
        self.client.rows[OLD] = self.shows(earlier)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)  # sent again, free
        await self.db.refresh(newer)
        self.assertEqual((newer.state, newer.resends, newer.older_unanswered), ("pending", 0, 0))
        # Sent again, and the clocks' difference passed: every word after it is its own.
        await self.past_the_doubt()
        self.assertEqual(await self.take("appointment_updated.timed_out", self.shows(earlier)), "not_written")
        self.assertEqual(await self.shown(), ("failed", "Failed"))

    async def test_an_older_timeout_just_after_the_resend_is_still_in_doubt(self):
        """Review, 2026-12-16: the resend in doubt set the count to none, and the older change's
        timeout, made just before the resend reached NexHealth but delivered after it, then failed
        the newer change. Until the clocks' difference has passed, a failure is still in doubt."""
        earlier, later, newer = await self.two_changes()
        self.assertEqual(await self.take("appointment_updated.failed", self.shows(later)), "resend")
        self.client.rows[OLD] = self.shows(later)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)  # free
        await self.db.refresh(newer)
        self.assertEqual((newer.older_unanswered, newer.resends), (0, 0))
        self.assertIsNotNone(newer.doubt_until)
        # The older one's timeout, delivered late: dated within the clocks' difference of the resend.
        self.assertEqual(await self.take("appointment_updated.timed_out", self.shows(earlier)), "resend")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(await self.bells(), [])
        await self.db.refresh(newer)
        window = newer.doubt_until
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)  # free again
        await self.db.refresh(newer)
        self.assertEqual((newer.resends, newer.doubt_until), (0, window))  # the window never moves on
        self.assertEqual(len(self.client.updates), 2)

    async def test_the_same_older_failure_twice_never_fails_the_newest(self):
        """Review, 2026-12-16: an older failure NexHealth sent twice (its retries) lowered the count
        twice, so the other older change's timeout then failed the newest."""
        first, second = self.visit + timedelta(hours=1), self.visit + timedelta(hours=2)
        await self.sent(action="updated", start=first, sent_from=_now() - timedelta(minutes=10))
        await self.sent(action="updated", start=second, sent_from=_now() - timedelta(minutes=8))
        newest = await self.sent(action="updated", start=self.visit + timedelta(hours=3),
                                 sent_from=_now() - timedelta(minutes=1))
        self.assertEqual(newest.older_unanswered, 2)
        nine_minutes_ago = _now() - timedelta(minutes=9)
        for _ in range(2):  # the first's failure, and the same message again
            self.assertEqual(await self.take("appointment_updated.failed", self.shows(first),
                                             happened=nine_minutes_ago), "earlier")
        await self.db.refresh(newest)
        self.assertEqual(newest.older_unanswered, 2)
        # The second's timeout, dated after the newest was sent: in doubt, never Failed.
        self.assertEqual(await self.take("appointment_updated.timed_out", self.shows(second)), "resend")
        self.assertEqual(await self.shown(), ("pending", "Pending"))
        self.assertEqual(await self.bells(), [])

    async def test_in_doubt_with_its_visit_started_it_is_read_and_failed_once_set_back(self):
        # Review, 2026-12-16: a failure that may have been the older change's failed the newer one
        # at its visit's time, though whether it was written was not known.
        started = (_now() - timedelta(hours=2)).replace(second=0, microsecond=0, tzinfo=None)
        earlier, later, newer = await self.two_changes(newer_start=started)
        self.assertEqual(await self.take("appointment_updated.timed_out", self.shows(later)), "resend")
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        self.assertEqual(self.client.updates, [])  # NexHealth takes no change to a visit that has started
        await self.db.refresh(newer)
        self.assertEqual(newer.state, "check")
        self.assertEqual((await self.shown(), await self.bells()), (("pending", "Pending"), []))
        self.client.rows[OLD] = self.shows(earlier)  # set back to as it was before the newer change
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("before the visit's time", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_a_doubt_costs_no_try_but_the_tries_still_end(self):
        earlier, later, newer = await self.two_changes()
        self.client.rows[OLD] = self.shows(later)
        await self.take("appointment_updated.failed", self.shows(later))  # in doubt: sent again, free
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        await self.past_the_doubt()
        await self.take("appointment_updated.failed", self.shows(later))  # its own: sent once more
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.take("appointment_updated.failed", self.shows(later))  # and again: not written
        await practice_writes.resend_for_clinic(self.db, self.harbour.id)
        self.assertEqual(len(self.client.updates), 2)
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("even when it was sent again", self.sync_log.reason)

    async def test_the_count_follows_every_older_change_still_waiting(self):
        first = await self.sent(action="updated", start=self.visit + timedelta(hours=1))
        second = await self.sent(action="updated", start=self.visit + timedelta(hours=2))
        third = await self.sent(action="updated", start=self.visit + timedelta(hours=3))
        self.assertEqual((first.older_unanswered, second.older_unanswered, third.older_unanswered), (0, 1, 2))
        # One whose word came already (it waits to be sent again) owes none.
        await self.take("appointment_updated.failed", self.shows(self.visit + timedelta(hours=3)))
        await self.db.refresh(third)
        self.assertEqual(third.state, "resend")
        fourth = await self.sent(action="updated", start=self.visit + timedelta(hours=4))
        self.assertEqual(fourth.older_unanswered, 2)  # the third's own count, nothing for its word


class FairTurnTests(WebhookTestCase):
    """Review, 2026-12-16: the same 40 clinics, in no order, could take every sweep, and the sweep
    could run out of time before its other work."""

    async def waiting(self, clinic, *, tried_minutes_ago=None, apt_num=OLD + 10):
        tried = _now() - timedelta(minutes=tried_minutes_ago) if tried_minutes_ago is not None else None
        write = PracticeWrite(id=uuid4(), clinic_id=clinic.id, kind="change", apt_num=apt_num,
                              sent={"start": "x", "end": "y", "chair": None, "cancelled": False},
                              starts_at=_now() + timedelta(days=2), sent_at=_now() - timedelta(hours=1),
                              state="resend", resends=0, turn_at=tried)
        self.db.add(write)
        await self.db.commit()
        return write

    async def sweep(self, **options):
        reached = []

        async def resend(db, clinic_id, *, until=None):
            reached.append(clinic_id)
            return 0

        @asynccontextmanager
        async def held(db, clinic_id):
            yield

        with patch.object(practice_writes, "resend_for_clinic", resend), \
                patch.object(practice_writes, "clinic_sync_lock", held):
            done = await practice_writes.resend_due(self.db, **options)
        return reached, done

    async def test_the_clinic_tried_least_recently_goes_first_never_tried_first_of_all(self):
        harbour = await self.waiting(self.harbour, tried_minutes_ago=10)
        lagoon = await self.waiting(self.lagoon, apt_num=OLD + 11)
        with patch.object(practice_writes, "CLINICS_PER_SWEEP", 1):
            self.assertEqual((await self.sweep())[0], [self.lagoon.id])
            lagoon.turn_at = _now() - timedelta(minutes=5)
            await self.db.commit()
            self.assertEqual((await self.sweep())[0], [self.harbour.id])  # tried 10 minutes ago, before it
        harbour.turn_at = lagoon.turn_at = _now() - timedelta(minutes=1)
        await self.db.commit()
        self.assertEqual(await self.sweep(), ([], {"clinics": 0, "settled": 0, "busy": 0, "later": 0}))  # a moment ago

    async def test_out_of_time_the_rest_are_first_next_time(self):
        await self.waiting(self.harbour)
        await self.waiting(self.lagoon, apt_num=OLD + 11)
        reached, done = await self.sweep(budget=0)
        self.assertEqual((reached, done["later"], done["clinics"]), ([], 2, 2))
        self.assertEqual(len((await self.sweep())[0]), 2)  # untouched, so still due

    async def test_a_busy_clinic_gives_its_turn_to_the_next(self):
        await self.waiting(self.harbour, tried_minutes_ago=10)
        await self.waiting(self.lagoon, tried_minutes_ago=5, apt_num=OLD + 11)
        reached = []

        async def resend(db, clinic_id, *, until=None):
            reached.append(clinic_id)
            return 0

        @asynccontextmanager
        async def harbour_busy(db, clinic_id):
            if clinic_id == self.harbour.id:
                raise practice_writes.ClinicBusyError("busy")
            yield

        with patch.object(practice_writes, "CLINICS_PER_SWEEP", 1), \
                patch.object(practice_writes, "resend_for_clinic", resend), \
                patch.object(practice_writes, "clinic_sync_lock", harbour_busy):
            self.assertEqual(await practice_writes.resend_due(self.db),
                             {"clinics": 1, "settled": 0, "busy": 1, "later": 0})
            await practice_writes.resend_due(self.db)
        self.assertEqual(reached, [self.lagoon.id])  # the busy one went behind it, its turn taken
        write = await self.db.scalar(select(PracticeWrite).where(PracticeWrite.clinic_id == self.harbour.id)
                                     .execution_options(populate_existing=True))
        self.assertEqual((write.state, write.resends), ("resend", 0))  # nothing sent, nothing counted

    async def test_a_clinic_whose_system_cannot_be_set_up_waits_while_the_others_go(self):
        # Review, 2026-12-16: its trouble returned before its turn was noted, so it came first again
        # at every run and, with few clinics a run, could hold the others back for good.
        harbour = await self.waiting(self.harbour, tried_minutes_ago=10)
        await self.waiting(self.lagoon, tried_minutes_ago=5, apt_num=OLD + 11)

        def broken_for_harbour(clinic):
            if clinic.id == self.harbour.id:
                raise ValueError("the clinic's key cannot be read")
            return self.system

        @asynccontextmanager
        async def held(db, clinic_id):
            yield

        reached, resend = [], practice_writes.resend_for_clinic

        async def noting(db, clinic_id, *, until=None):
            reached.append(clinic_id)
            return await resend(db, clinic_id, until=until)

        with patch.object(practice_writes, "CLINICS_PER_SWEEP", 1), \
                patch.object(practice_writes, "practice_system_for", broken_for_harbour), \
                patch.object(practice_writes, "resend_for_clinic", noting), \
                patch.object(practice_writes, "clinic_sync_lock", held), \
                self.assertLogs("app.services.practice_writes", "ERROR"):
            self.assertEqual((await practice_writes.resend_due(self.db))["settled"], 0)
            await self.db.refresh(harbour)
            self.assertEqual((harbour.state, harbour.resends), ("resend", 0))  # nothing sent, nothing counted
            waits = practice_writes._utc(harbour.turn_at) + practice_writes.TRY_EVERY - _now()
            self.assertAlmostEqual(waits.total_seconds(), practice_writes.SETUP_WAIT.total_seconds(), delta=5)
            await practice_writes.resend_due(self.db)
            await practice_writes.resend_due(self.db)  # the lagoon's was settled: nothing is due
        self.assertEqual(reached, [self.harbour.id, self.lagoon.id])  # the harbour's waited, not first again

    async def test_a_clinic_sends_a_few_writes_a_turn_and_none_out_of_time(self):
        for n in range(3):
            await self.waiting(self.harbour, apt_num=OLD + 20 + n)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id,
                                                                 until=time.monotonic() - 1), 0)
        left = (await self.db.scalars(select(PracticeWrite).execution_options(populate_existing=True))).all()
        self.assertEqual({(write.state, write.turn_at) for write in left}, {("resend", None)})  # untouched
        with patch.object(practice_writes, "WRITES_PER_TURN", 2), \
                patch.object(practice_writes, "_send_again", AsyncMock(return_value=True)):
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 2)
            self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)  # the third

    async def test_the_sweep_rings_the_resend_job_and_never_sends_itself(self):
        # Review, 2026-12-16: sent inside the sweep, a slow dental system took the sweep past its
        # 2-minute limit, and the sweep's other work with it.
        from rq.utils import import_attribute
        from app.infrastructure import line_queue
        from app.infrastructure.workers import appointments as worker

        @asynccontextmanager
        async def session():
            yield self.db

        rung = AsyncMock()
        with patch.object(worker, "worker_session", session), patch.object(line_queue, "ring_resend_writes", rung), \
                patch.object(practice_writes, "resend_due", AsyncMock(side_effect=AssertionError("sent in the sweep"))), \
                self.assertNoLogs("app.infrastructure.workers.appointments", "ERROR"):
            await worker._resend_unwritten()
            rung.assert_not_awaited()  # nothing due
            await self.waiting(self.harbour)
            await worker._resend_unwritten()
        rung.assert_awaited_once()
        self.assertIs(import_attribute(line_queue.RESEND_WRITES_JOB), worker.resend_writes_job)
        done = {"clinics": 1, "settled": 1, "busy": 0, "later": 0}
        with patch.object(worker, "worker_session", session), \
                patch.object(practice_writes, "resend_due", AsyncMock(return_value=done)) as job:
            self.assertEqual(await worker.resend_writes(), done)
        job.assert_awaited_once()

    async def test_a_try_is_noted_whatever_comes_of_it(self):
        await self.sent()
        await self.take("appointment_insertion.failed", self.row())

        async def down(appointment_id):
            raise NexHealthUnavailableError("Dentrix could not be reached")

        self.client.appointment = down
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)
        write = await self.db.scalar(select(PracticeWrite).execution_options(populate_existing=True))
        self.assertEqual(write.state, "resend")
        self.assertIsNotNone(write.turn_at)
        self.client.appointment = AsyncMock(side_effect=AssertionError("asked again at once"))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)  # its next turn
        await self.next_sweep()
        self.client.appointment = FakeClient.appointment.__get__(self.client)
        self.client.rows[OLD] = self.row()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)

    async def test_a_write_sent_back_goes_first_in_line(self):
        moved = self.visit + timedelta(hours=2)
        write = await self.sent(action="updated", start=moved)
        await self.take("appointment_updated.failed", self.row())
        self.client.rows[OLD] = self.row()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        await self.db.refresh(write)
        self.assertIsNotNone(write.turn_at)
        await self.take("appointment_updated.failed", self.row())  # the change sent again: not written
        await self.db.refresh(write)
        self.assertEqual((write.state, write.turn_at), ("resend", None))  # due at once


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

        async def resend(db, clinic_id, *, until=None):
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


class NewerChangeTests(WebhookTestCase):
    """Review, 2026-12-16: a change NexHealth did not write was sent again over a newer one the
    front desk had made meanwhile. A change is sent again only when nothing newer would be lost."""

    def shows(self, start, **fields):
        at = start.replace(tzinfo=timezone.utc)
        return self.row(start_time=_iso(at), end_time=_iso(at + timedelta(minutes=30)), **fields)

    async def failed(self):
        """A move sent ten minutes ago, which NexHealth said it did not write eight minutes ago."""
        self.moved = self.visit + timedelta(hours=2)
        write = await self.sent(action="updated", start=self.moved, sent_from=_now() - timedelta(minutes=10))
        self.told = _now() - timedelta(minutes=8)
        self.assertEqual(await self.take("appointment_updated.failed", self.row(), happened=self.told), "resend")
        return write

    async def desk_moved(self, desk):
        """FumiSync took the front desk's move from the dental system (the clinic line)."""
        self.appointment.start_time = f"{desk:%Y-%m-%d %H:%M:%S}"
        self.appointment.end_time = f"{desk + timedelta(minutes=30):%Y-%m-%d %H:%M:%S}"
        await self.db.commit()

    async def test_a_newer_change_taken_from_the_front_desk_stands(self):
        write = await self.failed()
        desk = self.visit + timedelta(hours=4)
        await self.desk_moved(desk)
        self.client.rows[OLD] = self.shows(desk, updated_at=_iso(_now() - timedelta(minutes=5)))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])
        await self.db.refresh(write)
        self.assertEqual((write.state, write.answer), ("written", practice_writes.SUPERSEDED))
        await self.db.refresh(self.sync_log)
        self.assertEqual((self.sync_log.sync_status, self.sync_log.write_state, self.sync_log.operation),
                         (SyncStatus.PROCESSED, None, "superseded"))
        self.assertIn("that newer change stands", self.sync_log.reason)
        self.assertEqual(await self.bells(), [])  # the CRM shows the newer one: nobody needs telling

    async def test_a_front_desk_change_waiting_in_the_line_is_taken_first(self):
        write = await self.failed()
        desk = self.visit + timedelta(hours=4)
        self.client.rows[OLD] = self.shows(desk)
        event = InboundEvent(id=uuid4(), clinic_id=self.harbour.id, origin="practice", crm_type=self.harbour.crm_type,
                             event_id=f"practice:{OLD}", payload="{}", processing_status="queued")
        self.db.add(event)
        await self.db.commit()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 0)  # waits its turn
        self.assertEqual(self.client.updates, [])
        await self.db.refresh(write)
        self.assertEqual(write.state, "resend")
        # The line took it: the front desk's move stands.
        event.processing_status = "processed"
        await self.desk_moved(desk)
        await self.next_sweep()
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])
        await self.db.refresh(write)
        self.assertEqual(write.answer, practice_writes.SUPERSEDED)

    async def test_changed_there_with_nothing_come_of_it_is_for_the_team(self):
        write = await self.failed()
        desk = self.visit + timedelta(hours=4)
        self.client.rows[OLD] = self.shows(desk, updated_at=_iso(_now() - timedelta(minutes=2)))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])  # never sent over it
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("cannot tell whether someone changed it there", self.sync_log.reason)
        self.assertEqual(len(await self.bells()), 2)

    async def test_a_front_desk_move_just_after_the_failure_is_never_overwritten(self):
        # Review, 2026-12-16: a move made within moments of NexHealth's word was taken for its
        # record being set back, and the old change was sent over it.
        await self.failed()
        desk = self.visit + timedelta(hours=4)
        self.client.rows[OLD] = self.shows(desk, updated_at=_iso(self.told + timedelta(seconds=20)))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])
        self.assertEqual(await self.shown(), ("failed", "Failed"))
        self.assertIn("cannot tell whether someone changed it there", self.sync_log.reason)

    async def test_its_word_kept_while_it_waited_is_taken_before_sending_again(self):
        # Review, 2026-12-16: the appointment showing the change came while it waited to be sent
        # again; it was kept, never looked at, and the change was sent over its own confirmation.
        write = await self.failed()
        await self.take("appointment_updated", self.shows(self.moved))
        self.assertEqual(len(await self.kept()), 1)
        self.client.rows[OLD] = self.shows(self.moved)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])
        self.assertEqual(await self.shown(), ("processed", "Synced"))
        self.assertEqual(await self.kept(), [])
        await self.db.refresh(write)
        self.assertEqual(write.resends, 0)

    async def test_its_complete_word_kept_while_it_waited_is_taken_too(self):
        # Review, 2026-12-16: only a plain appointment_updated was looked at; a .complete was not.
        await self.failed()
        await self.take("appointment_updated.complete", self.shows(self.moved))
        self.client.rows[OLD] = self.shows(self.moved)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_kept_failure_and_confirmation_come_out_as_they_came(self):
        # Review, 2026-12-16: words kept before the change was saved were taken by other rules than
        # the same words come later. A failure then the confirmation: written, not sent again.
        self.moved = self.visit + timedelta(hours=2)
        await self.take("appointment_updated.failed", self.row())
        await self.take("appointment_updated", self.shows(self.moved))
        await self.sent(action="updated", start=self.moved, sent_from=_now() - timedelta(seconds=5))
        self.assertEqual(len(await self.kept()), 1)  # the confirmation, kept for its write waiting to be sent again
        self.client.rows[OLD] = self.shows(self.moved)
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [])
        self.assertEqual(await self.shown(), ("processed", "Synced"))

    async def test_a_record_set_back_as_it_failed_is_sent_again(self):
        write = await self.failed()
        # NexHealth set its record back to what the dental system holds as it said so.
        self.client.rows[OLD] = self.row(updated_at=_iso(self.told + timedelta(seconds=20)))
        self.assertEqual(await practice_writes.resend_for_clinic(self.db, self.harbour.id), 1)
        self.assertEqual(self.client.updates, [(OLD, {"start_time": write.sent["start"], "end_time": write.sent["end"],
                                                      "operatory_id": 328984})])
        self.assertEqual(await self.shown(), ("pending", "Pending"))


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
        await practice_writes.let_go_of_old_words(self.db)  # the sweep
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
