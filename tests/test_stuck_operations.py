"""Resolving outside actions whose outcome is unknown (SQLite and fake providers only)."""
from contextlib import asynccontextmanager
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from local_database import close_local_session, local_session
from app.infrastructure.database import reload_expired
from app.infrastructure import line_queue
from app.infrastructure.workers import appointments as sweep_worker, stuck_actions
from app.models.entities import (
    Appointments, Audit_logs, ExternalOperation, LedgerStatus, Patients, PaymentTransaction, PaymentTransactionStatus,
    RegisteredClinics, Wallet, WalletLedgerEntry, WalletStatus, WalletType,
)
from app.schemas.api import AppointmentRequest
from app.security.encryption import decode_json_secret
from app.services import reconciliation_service as reconciliation
from app.services.appointment_service import AppointmentService, OpenDentalSyncError
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.client import OpenDentalNotFoundError
from app.services.audit_logs import FUMISYNC
from app.services.billing import top_up_confirmation
from app.services.billing.funding_service import ToroForgeFundingService
from app.services.errors import Conflict, InvalidRequest, NotFound
from app.services.external_operations import ExternalOperations
from app.integrations.practice.ports import ChairBooking
from app.services.reconciliation_checks import NOT_DONE, UNCLEAR, Finding, ProviderChecks, look_elsewhere_for_patient
from clinic_rows import connections

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


def clinic_row(**values):
    return RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Test", clinic_number=1, clinic_timezone="UTC",
                             integrations=connections(), owner_id=uuid4(), **values)


class ReconciliationTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        # Registered at once, so a setup that fails later still closes the database.
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        # Closing a funding start empties the wallet pages' cache, in Redis.
        self.caches = [patch("app.services.billing.funding_service.invalidate_billing_scope")]
        for cache in self.caches:
            cache.start()
            self.addCleanup(cache.stop)
        self.fake_providers_checks = self.fake_providers()

    def fake_providers(self):
        """Read-only provider clients for the automatic checks; tests set what they answer."""
        self.toroforge_payment = AsyncMock(return_value=None)  # ToroForge's record of one top-up
        self.opendental = SimpleNamespace(search_patients=AsyncMock(return_value=[]),
                                          get_appointments_in_operatory=AsyncMock(return_value=[]),
                                          get_patient_appointments=AsyncMock(return_value=[]))
        return ProviderChecks(
            self.db,
            payments=SimpleNamespace(get_payment_by_txid=self.toroforge_payment,
                                     client=SimpleNamespace(config=SimpleNamespace(admin="admin", adminpwd="pwd"))),
            practice_for=lambda clinic: OpenDentalPractice(self.opendental))

    async def auto(self, **options):
        return await reconciliation.auto_resolve(self.db, self.fake_providers_checks, **options)

    async def make_old(self, row, by=timedelta(hours=1)):
        # Pretend the row was created a while ago, past the "may still be running" window.
        row.created_at = datetime.now(timezone.utc) - by
        await self.db.commit()

    async def audit_actions(self):
        return [row.action for row in (await self.db.scalars(select(Audit_logs))).all()]


class AppointmentTestCase(ReconciliationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clinic = clinic_row()
        self.db.add(self.clinic)
        await self.db.commit()
        self.provider = SimpleNamespace(create_appointments=AsyncMock(side_effect=TimeoutError("no answer")))
        self.service = AppointmentService(self.db, self.clinic, OpenDentalPractice(self.provider))
        self.req = AppointmentRequest(date_str="2026-10-17", start_str="09:00", end_str="09:30", status="Scheduled",
                                      calendar_id="calendar", event_id="event", contact_id="contact", pat_id=uuid4(),
                                      pat_Num=12, clinic_timezone="UTC", commslog="", pop_up="")

    async def create(self):
        return await self.service.create_appointment(self.req, chair=1, start_dt=datetime(2026, 10, 17, 9),
                                                     end_dt=datetime(2026, 10, 17, 9, 30))

    async def stuck_appointment(self):
        with self.assertRaises(OpenDentalSyncError):
            await self.create()
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        return item


class AppointmentResolutionTests(AppointmentTestCase):
    async def test_appointment_found_in_opendental_is_reused_not_booked_again(self):
        item = await self.stuck_appointment()
        self.assertEqual((item.action, item.context["clinic"]), ("appointment_create", str(self.clinic.id)))
        self.assertIn("OpenDental", item.where_to_check)
        await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi", fields={"AptNum": "42"})
        self.assertEqual(await self.create(), {"AptNum": 42})
        self.provider.create_appointments.assert_awaited_once()

    async def test_appointment_missing_in_opendental_is_booked_on_the_next_attempt(self):
        item = await self.stuck_appointment()
        await reconciliation.resolve(self.db, item.id, happened=False, resolved_by="Funmi")
        self.provider.create_appointments.side_effect = None
        self.provider.create_appointments.return_value = {"AptNum": 77}
        self.assertEqual(await self.create(), {"AptNum": 77})
        self.assertEqual(self.provider.create_appointments.await_count, 2)

    async def test_an_appointment_number_typed_by_hand_is_taken_exactly_or_refused(self):
        # The rule OpenDental's own answers follow: int() would record "-12" as -12 and "٣" as 3.
        item = await self.stuck_appointment()
        for typed in ("abc", "0", "-12", "+7", "1_000", "٣", "7.9"):
            with self.subTest(typed=typed), self.assertRaisesRegex(InvalidRequest, "AptNum must be"):
                await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi",
                                             fields={"AptNum": typed})
        self.assertEqual([stuck.id for stuck in await reconciliation.list_unknown_outcomes(self.db)], [item.id])
        await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi", fields={"AptNum": " 42 "})
        self.assertEqual(await self.create(), {"AptNum": 42})


class BookingTestCase(AppointmentTestCase):
    """The whole booking path (book): two chairs, a fake OpenDental, caches switched off."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clinic.operatory_calendar_map = {"Scheduled": [{"calendar_id": "calendar", "operatories": [1, 2]}]}
        await self.db.commit()
        self.in_opendental = {1: [], 2: []}  # what each chair holds on 2026-10-17
        self.provider.get_appointments_in_operatory = AsyncMock(side_effect=lambda op, start, end, offset=0: self.in_opendental[int(op)])
        self.provider.update_appointment = AsyncMock(side_effect=self.opendental_moves)
        self.provider.get_appointment = AsyncMock(side_effect=self.opendental_has)
        self.provider.get_patient_appointments = AsyncMock(side_effect=lambda patient, offset=0: [
            row for rows in self.in_opendental.values() for row in rows if row.get("PatNum") == patient][offset:offset + 100])
        self.booking_caches = [patch(f"app.services.appointment_service.{name}", AsyncMock(return_value=None))
                               for name in ("set_operatory_day_appointments_cached", "invalidate_operatory_day_cache")]
        for cache in self.booking_caches:
            cache.start()
            self.addCleanup(cache.stop)

    async def appointment_row(self):
        return await self.db.scalar(select(Appointments).filter_by(clinic_id=self.clinic.id, event_id="event"))

    def opendental_creates(self, apt_num):
        """OpenDental books the next new appointment as apt_num."""
        async def create(appointment_data):
            self.in_opendental[int(appointment_data.Op)].append({
                "AptNum": apt_num, "PatNum": appointment_data.PatNum, "AptDateTime": appointment_data.AptDateTime,
                "Pattern": appointment_data.Pattern, "AptStatus": appointment_data.AptStatus})
            return {"AptNum": apt_num}
        self.provider.create_appointments = AsyncMock(side_effect=create)

    async def opendental_moves(self, Aptnum, appointment_data):
        for rows in self.in_opendental.values():
            for row in rows:
                if row["AptNum"] == Aptnum:
                    rows.remove(row)
                    row.update(AptDateTime=appointment_data.AptDateTime, Pattern=appointment_data.Pattern,
                               AptStatus=appointment_data.AptStatus)
                    self.in_opendental[int(appointment_data.Op)].append(row)
                    return {}
        raise OpenDentalNotFoundError("OpenDental has no such record")

    async def opendental_has(self, Aptnum):
        for chair, rows in self.in_opendental.items():
            for row in rows:
                if row["AptNum"] == Aptnum:
                    return {"AptStatus": "Scheduled", **row, "Op": chair}
        raise OpenDentalNotFoundError("OpenDental has no such record")


class BookingAfterResolutionTests(BookingTestCase):
    """Once a timed-out create is settled, the next attempt must not book again."""

    async def booked_at_nine_in_chair_one(self):
        """The first attempt timed out, but OpenDental did create appointment 42; someone confirmed it."""
        with self.assertRaises(OpenDentalSyncError):
            await self.service.book(self.req)
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi", fields={"AptNum": "42"})
        self.in_opendental[1] = [{"AptNum": 42, "PatNum": 12, "AptDateTime": "2026-10-17 09:00:00", "Pattern": "XXXXXX"}]

    async def test_the_retry_reuses_the_confirmed_appointment_instead_of_booking_again(self):
        await self.booked_at_nine_in_chair_one()
        booking = await self.service.book(self.req)
        self.assertEqual((booking.apt_num, booking.action), (42, "created"))
        self.provider.create_appointments.assert_awaited_once()  # only the first, timed-out attempt
        self.assertEqual((await self.appointment_row()).AptNum, 42)
        self.assertEqual((await self.db.scalar(select(ExternalOperation))).state, "applied")

    async def test_a_later_reschedule_moves_the_confirmed_appointment(self):
        await self.booked_at_nine_in_chair_one()
        moved = self.req.model_copy(update={"start_str": "10:00", "end_str": "10:30"})
        booking = await self.service.book(moved)
        self.assertEqual((booking.apt_num, booking.action), (42, "updated"))
        self.provider.create_appointments.assert_awaited_once()
        self.assertEqual(self.provider.update_appointment.await_args.kwargs["Aptnum"], 42)


class NewerEventWinsTests(BookingTestCase):
    """John books 09:00 (event A), then moves to 11:00 (event B). A's job is retried after B ran."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.opendental_creates(50)
        self.a_arrived = datetime(2026, 10, 1, 9, 0, 0, tzinfo=timezone.utc)
        self.b_arrived = self.a_arrived + timedelta(seconds=20)
        self.event_a = self.req  # 09:00
        self.event_b = self.req.model_copy(update={"start_str": "11:00", "end_str": "11:30"})

    async def test_an_older_event_that_runs_late_changes_nothing(self):
        await self.service.book(self.event_b, received_at=self.b_arrived)
        self.provider.update_appointment.reset_mock()

        late = await self.service.book(self.event_a, received_at=self.a_arrived)

        self.assertEqual((late.apt_num, late.action), (50, "superseded"))
        self.provider.update_appointment.assert_not_awaited()  # OpenDental keeps 11:00
        row = await self.appointment_row()
        self.assertEqual(row.start_time.strip(), "2026-10-17 11:00:00")
        self.assertEqual(row.last_event_received_at.replace(tzinfo=timezone.utc), self.b_arrived)

    async def test_events_in_arrival_order_end_with_the_newest(self):
        await self.service.book(self.event_a, received_at=self.a_arrived)
        moved = await self.service.book(self.event_b, received_at=self.b_arrived)
        self.assertEqual((moved.apt_num, moved.action), (50, "updated"))
        self.assertEqual((await self.appointment_row()).start_time.strip(), "2026-10-17 11:00:00")

    async def test_a_late_event_still_sends_the_comm_log_the_appointment_never_had(self):
        self.provider.create_commslog = AsyncMock(return_value={})
        await self.service.book(self.event_b, received_at=self.b_arrived)  # B carried no comm log
        with_note = self.event_a.model_copy(update={"commslog": "Patient confirmed by phone"})

        late = await self.service.book(with_note, received_at=self.a_arrived)

        self.assertEqual(late.action, "superseded")
        self.provider.update_appointment.assert_not_awaited()  # the appointment itself is left alone
        self.provider.create_commslog.assert_awaited_once()
        self.assertTrue((await self.appointment_row()).commslog_done)

    async def test_the_same_event_run_twice_is_not_superseded_by_itself(self):
        await self.service.book(self.event_a, received_at=self.a_arrived)
        again = await self.service.book(self.event_a, received_at=self.a_arrived)
        self.assertEqual(again.action, "unchanged")


class SentButNotSavedTests(BookingTestCase):
    """Codex, 2026-12-06: OpenDental took the comm log (or pop-up) and the journal saved its
    receipt, but saving commslog_done failed. A newer event with other text then reused the
    appointment's key: the journal refused it (OperationRequestMismatch), so that event, and every
    later one carrying text, failed until the dead queue, though its appointment went through.
    One per appointment: the receipt now counts as sent, and the newer text is never sent."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.opendental_creates(50)
        self.provider.create_commslog = AsyncMock(return_value={})
        self.provider.create_pops = AsyncMock(return_value={})
        self.at = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)

    def event(self, minutes, *, start="09:00", end="09:30", commslog="", pop_up=""):
        return self.req.model_copy(update={"start_str": start, "end_str": end, "commslog": commslog,
                                           "pop_up": pop_up}), self.at + timedelta(minutes=minutes)

    async def book(self, minutes, **change):
        req, received_at = self.event(minutes, **change)
        return await self.service.book(req, received_at=received_at)

    async def after_failure(self):
        # What the worker does after a failed event.
        await self.db.rollback()
        await reload_expired(self.db, self.clinic)

    async def sent_but_not_saved(self, action, req, received_at):
        """The event books, OpenDental takes its comm log or pop-up, then the save of the flag fails."""
        real_commit, failed = self.db.commit, []

        async def commit():
            if not failed and any(isinstance(row, ExternalOperation) and row.action == action and row.state == "applied"
                                  for row in self.db.dirty):
                failed.append(action)
                raise OperationalError("COMMIT", {}, Exception("connection dropped"))
            await real_commit()

        self.db.commit = commit
        try:
            with self.assertRaises(OperationalError):
                await self.service.book(req, received_at=received_at)
        finally:
            self.db.commit = real_commit
        await self.after_failure()
        self.assertEqual(failed, [action])

    async def journal(self, action):
        return await self.db.scalar(select(ExternalOperation.state).where(ExternalOperation.action == action))

    async def flags(self):
        row = await self.db.scalar(select(Appointments).filter_by(clinic_id=self.clinic.id, event_id="event")
                                   .execution_options(populate_existing=True))
        return row.commslog_done, row.popups_done

    async def test_a_newer_comm_log_text_takes_the_one_already_sent(self):
        await self.sent_but_not_saved("commslog", *self.event(0, commslog="Booked 09:00"))
        self.assertEqual((await self.flags(), await self.journal("commslog")), ((False, False), "succeeded"))

        moved = await self.book(1, start="11:00", end="11:30", commslog="Moved to 11:00")

        self.assertEqual((moved.apt_num, moved.action), (50, "updated"))
        self.assertEqual((await self.flags())[0], True)
        self.assertEqual(await self.journal("commslog"), "applied")
        self.provider.create_commslog.assert_awaited_once()  # the first text only: one per appointment

    async def test_a_newer_popup_text_takes_the_one_already_sent(self):
        await self.sent_but_not_saved("popup", *self.event(0, pop_up="Bring X-rays"))

        moved = await self.book(1, start="11:00", end="11:30", pop_up="Bring the referral")

        self.assertEqual((moved.apt_num, moved.action), (50, "updated"))
        self.assertEqual((await self.flags())[1], True)
        self.assertEqual(await self.journal("popup"), "applied")
        self.provider.create_pops.assert_awaited_once()

    async def test_it_recovers_after_the_event_that_sent_it_is_gone(self):
        # A change without a comm log went through and closed the first event as superseded, so
        # the event whose own text matched the receipt never runs again.
        await self.sent_but_not_saved("commslog", *self.event(0, commslog="Booked 09:00"))
        await self.book(1, start="12:00", end="12:30")
        self.assertEqual(await self.journal("commslog"), "succeeded")

        later = await self.book(2, start="13:00", end="13:30", commslog="Moved to 13:00")

        self.assertEqual(later.action, "updated")
        self.assertEqual((await self.flags())[0], True)
        self.provider.create_commslog.assert_awaited_once()

    async def test_a_comm_log_whose_outcome_is_unknown_is_left_for_a_person_whatever_the_text(self):
        # A timed-out comm log may be in OpenDental: nothing is sent until a person settles it
        # (tools.stuck_operations). A newer event with other text carries on without it, as one
        # with the same text already did, instead of failing on the journal's mismatch.
        self.provider.create_commslog = AsyncMock(side_effect=TimeoutError("no answer"))
        with self.assertRaises(OpenDentalSyncError):
            await self.book(0, commslog="Booked 09:00")
        await self.after_failure()

        moved = await self.book(1, start="11:00", end="11:30", commslog="Moved to 11:00")

        self.assertEqual(moved.action, "updated")
        self.assertEqual((await self.flags())[0], False)
        self.assertEqual(await self.journal("commslog"), "uncertain")
        self.provider.create_commslog.assert_awaited_once()

    async def test_the_journal_still_refuses_one_key_for_two_requests(self):
        # The fix reads the receipt before sending; the journal's own guard is unchanged.
        from app.domain.operations import OperationRequestMismatch
        await self.service.handle_commslog(self.event(0, commslog="Booked 09:00")[0])
        with self.assertRaises(OperationRequestMismatch):
            await self.service.handle_commslog(self.event(1, commslog="Moved to 11:00")[0])


class FundingTestCase(ReconciliationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.wallet = Wallet(id=uuid4(), clinic_id=uuid4(), wallet_type=WalletType.CLINIC, name="Test",
                             status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0)
        self.db.add(self.wallet)
        await self.db.commit()
        # The API stopped while waiting for ToroForge (a deploy restarting it): the start's row is
        # saved, its answer never is. Any answer, or an error, settles a start at once (owner,
        # 2026-12-10); only this leaves one pending, for the stuck-actions check.
        self.client = SimpleNamespace(initialize_payment=AsyncMock(side_effect=asyncio.CancelledError()),
                                      client=SimpleNamespace(config=SimpleNamespace(admin="test", adminpwd="test")))
        self.service = ToroForgeFundingService(self.db, self.client)

    async def initialize(self, key="first"):
        return await self.service.initialize_wallet_funding(
            wallet_id=self.wallet.id, request_id=key, amount="10", currency="USD", payment_type="card",
            success_url="https://example.com/ok", cancel_url="https://example.com/no", started_by=FUMISYNC)

    async def stuck_funding(self, *, old=True):
        with self.assertRaises(asyncio.CancelledError):
            await self.initialize()
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        if old:
            await self.make_old(await self.db.get(PaymentTransaction, item.id))
        return item


class FundingStartResolutionTests(FundingTestCase):
    async def test_a_fresh_funding_start_is_left_alone_unless_forced(self):
        item = await self.stuck_funding(old=False)
        self.assertTrue(item.may_still_be_running)
        with self.assertRaisesRegex(Conflict, "may still be running"):
            await reconciliation.resolve(self.db, item.id, happened=False, resolved_by="Funmi")
        await self.db.rollback()
        await reconciliation.resolve(self.db, item.id, happened=False, resolved_by="Funmi", force=True)
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])

    async def test_a_funding_start_without_a_link_is_closed_and_a_new_top_up_allowed(self):
        item = await self.stuck_funding()
        self.assertEqual(item.context["amount"], "10.00 USD")
        summary = await reconciliation.resolve(self.db, item.id, happened=False, resolved_by="Funmi")
        self.assertIn("new top-up", summary)
        payment = await self.db.get(PaymentTransaction, item.id)
        self.assertEqual(payment.status, PaymentTransactionStatus.FAILED)
        self.assertEqual((await self.db.scalars(select(WalletLedgerEntry))).one().status, LedgerStatus.FAILED)
        # The clinic's log says our team closed it, never who in our team.
        closed = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_failed"))).one()
        self.assertEqual((closed.actor_name, closed.clinic_id), ("FumiSync support", self.wallet.clinic_id))
        self.assertNotIn("Funmi", closed.summary)
        self.assertEqual(decode_json_secret(closed.details["encrypted"])["by"], "Funmi")  # kept for us

        self.client.initialize_payment.side_effect = None
        self.client.initialize_payment.return_value = {"result": True, "data": [{"TX_ID": "TX-NEW"}]}
        self.assertEqual((await self.initialize(key="second"))["status"], "pending")
        self.assertEqual(self.client.initialize_payment.await_count, 2)

    async def test_a_payment_found_at_toroforge_is_linked_but_never_credited_here(self):
        item = await self.stuck_funding()
        summary = await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi",
                                               fields={"TX_ID": "TX-FOUND"})
        self.assertIn("verify the deposit", summary)
        payment = await self.db.get(PaymentTransaction, item.id)
        self.assertEqual((payment.status, payment.external_payment_id), (PaymentTransactionStatus.PENDING, "TX-FOUND"))
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor, 0)
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])


class GuardTests(ReconciliationTestCase):
    async def in_flight(self, *, old):
        operation = ExternalOperation(id=uuid4(), operation_key=f"commslog:{uuid4()}:hash", resource_id=uuid4(),
                                      action="commslog", request_hash="hash", state="in_flight")
        self.db.add(operation)
        await self.db.commit()
        if old:
            await self.make_old(operation)
        return operation

    async def test_finished_operations_are_not_listed(self):
        for state in ("succeeded", "applied", "failed"):
            self.db.add(ExternalOperation(id=uuid4(), operation_key=f"popup:{uuid4()}:{state}", resource_id=uuid4(),
                                          action="popup", request_hash="hash", state=state))
        await self.db.commit()
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])

    async def test_a_call_that_may_still_be_running_needs_force(self):
        operation_id = (await self.in_flight(old=False)).id  # the refusal's rollback expires the row
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        self.assertTrue(item.may_still_be_running)
        with self.assertRaisesRegex(Conflict, "may still be running"):
            await reconciliation.resolve(self.db, operation_id, happened=True, resolved_by="Funmi")
        await self.db.rollback()
        summary = await reconciliation.resolve(self.db, operation_id, happened=True, resolved_by="Funmi", force=True)
        self.assertIn("reuses the result", summary)

    async def test_an_old_crashed_call_resolves_without_force(self):
        operation = await self.in_flight(old=True)
        await reconciliation.resolve(self.db, operation.id, happened=False, resolved_by="Funmi")
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])

    async def test_unknown_ids_and_anonymous_resolutions_are_refused(self):
        with self.assertRaises(NotFound):
            await reconciliation.resolve(self.db, uuid4(), happened=False, resolved_by="Funmi")
        operation = await self.in_flight(old=True)
        with self.assertRaisesRegex(InvalidRequest, "who checked"):
            await reconciliation.resolve(self.db, operation.id, happened=False, resolved_by="  ")


class ResolveCommandTests(ReconciliationTestCase):
    """Our team settles one by hand (tools.stuck_operations resolve) when the worker cannot."""

    async def run_resolve(self, item_id, *, happened):
        from tools import stuck_operations

        @asynccontextmanager
        async def session():
            yield self.db
        args = SimpleNamespace(id=item_id, happened=happened, by="Funmi", note="no comm log in OpenDental",
                               set=None, force=False)
        with patch.object(stuck_operations, "AsyncSessionLocal", session), patch("builtins.print") as printed:
            code = await stuck_operations.run_resolve(args)
        return code, printed.call_args.args[0]

    async def test_the_resolve_command_records_the_answer(self):
        operation = ExternalOperation(id=uuid4(), operation_key=f"commslog:{uuid4()}:hash", resource_id=uuid4(),
                                      action="commslog", request_hash="hash", state="uncertain")
        self.db.add(operation)
        await self.db.commit()
        self.assertEqual(await self.run_resolve(operation.id, happened=False),
                         (0, "Recorded as not done. The next attempt calls the provider again."))
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])
        self.assertEqual(await self.audit_actions(), ["operator_resolved_not_done"])

    async def test_a_refusal_is_printed_and_nothing_changes(self):
        self.assertEqual(await self.run_resolve(uuid4(), happened=False),
                         (1, "Not resolved: No stuck operation or funding start has that id"))
        self.assertEqual(await self.audit_actions(), [])


# ------------------------------------------------------- automatic checks

class AutomaticFundingTests(FundingTestCase):
    """A funding start never got ToroForge's answer, so nobody got its checkout link: it is closed
    once an hour old (owner, 2026-12-10). Every top-up is paid into FumiSync's one project wallet,
    so ToroForge's payments could not say whose it was, and are never asked."""

    async def test_a_funding_start_under_an_hour_old_waits(self):
        item = await self.stuck_funding(old=False)
        await self.make_old(await self.db.get(PaymentTransaction, item.id), by=timedelta(minutes=30))
        [result] = await self.auto()
        self.assertEqual(result.outcome, "waiting")
        self.assertEqual((await self.db.get(PaymentTransaction, item.id)).status, PaymentTransactionStatus.PENDING)

    async def test_a_waiting_funding_start_is_asked_again_at_its_time(self):
        item = await self.stuck_funding(old=False)
        await self.make_old(await self.db.get(PaymentTransaction, item.id), by=timedelta(minutes=30))
        self.assertEqual([result.outcome for result in await self.auto()], ["waiting"])
        payment = await self.db.get(PaymentTransaction, item.id, populate_existing=True)
        self.assertEqual(payment.next_check_at - payment.checked_at, reconciliation.ASK_AGAIN_AFTER["waiting"])
        self.assertEqual(await self.auto(), [])  # not before its time
        payment.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await self.db.commit()
        self.assertEqual([result.outcome for result in await self.auto()], ["waiting"])

    async def test_no_payment_after_an_hour_closes_the_funding_start(self):
        item = await self.stuck_funding()
        await self.make_old(await self.db.get(PaymentTransaction, item.id), by=timedelta(hours=2))
        [result] = await self.auto()
        self.assertEqual(result.outcome, "resolved")
        self.assertEqual((await self.db.get(PaymentTransaction, item.id)).status, PaymentTransactionStatus.FAILED)
        # Closed by the app on its own: not by our team.
        closed = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_failed"))).one()
        self.assertEqual((closed.actor_name, closed.actor_kind), ("FumiSync (automatic)", "fumisync"))
        self.toroforge_payment.assert_not_awaited()


class AutomaticOtherOperationTests(ReconciliationTestCase):
    async def test_comm_logs_and_popups_are_left_for_a_person(self):
        self.db.add(ExternalOperation(id=uuid4(), operation_key=f"commslog:{uuid4()}:hash", resource_id=uuid4(),
                                      action="commslog", request_hash="hash", state="uncertain"))
        await self.db.commit()
        await self.make_old((await self.db.scalars(select(ExternalOperation))).one(), by=timedelta(hours=2))
        [result] = await self.auto()
        self.assertEqual(result.outcome, "needs a person")


class AutomaticAppointmentTests(AppointmentTestCase):
    async def test_an_appointment_found_in_opendental_is_reused(self):
        item = await self.stuck_appointment()
        await self.make_old(await self.db.get(ExternalOperation, item.id), by=timedelta(minutes=20))
        self.opendental.get_appointments_in_operatory.return_value = [
            {"AptNum": 41, "PatNum": 99, "AptDateTime": "2026-10-17 09:00:00", "Pattern": "XXXXXX"},
            {"AptNum": 42, "PatNum": 12, "AptDateTime": "2026-10-17 09:00:00", "Pattern": "XXXXXX"},
            {"AptNum": 43, "PatNum": 12, "AptDateTime": "2026-10-17 11:00:00", "Pattern": "XXXXXX"},
        ]
        [result] = await self.auto()
        self.assertEqual(result.outcome, "resolved")
        self.opendental.get_appointments_in_operatory.assert_awaited_once_with("1", "2026-10-17", "2026-10-17", offset=0)
        self.assertEqual(await self.create(), {"AptNum": 42})
        self.provider.create_appointments.assert_awaited_once()  # never booked twice

    async def test_a_booking_that_may_have_been_moved_is_left_for_a_person(self):
        item = await self.stuck_appointment()
        operation = await self.db.get(ExternalOperation, item.id)
        await self.make_old(operation, by=timedelta(hours=2))
        entered = (operation.created_at.replace(tzinfo=None) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.opendental.get_patient_appointments.side_effect = [
            [{"AptNum": 88, "PatNum": 12, "AptDateTime": "2026-10-17 11:00:00", "Pattern": "XXXXXX", "SecDateTEntry": entered}], []]
        [result] = await self.auto()
        self.assertEqual(result.outcome, "needs a person")
        operation = await self.db.get(ExternalOperation, item.id, populate_existing=True)
        self.assertEqual(operation.state, "uncertain")  # not closed as not done

    async def test_an_appointment_missing_after_an_hour_is_booked_on_the_next_attempt(self):
        item = await self.stuck_appointment()
        await self.make_old(await self.db.get(ExternalOperation, item.id), by=timedelta(hours=2))
        [result] = await self.auto()
        self.assertEqual(result.outcome, "resolved")
        self.provider.create_appointments.side_effect = None
        self.provider.create_appointments.return_value = {"AptNum": 77}
        self.assertEqual(await self.create(), {"AptNum": 77})


class LookElsewhereTests(ReconciliationTestCase):
    """A booking missing from its slot is only not done if nothing else for the patient could be it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clinic = clinic_row()
        self.clinic.clinic_timezone = "America/New_York"
        patient = Patients(id=uuid4(), FName="Ada", LName="Lovelace", Gender="F", phone="555", contact_id="c1",
                           clinic_id=self.clinic.id)
        self.db.add_all([self.clinic, patient])
        await self.db.commit()
        # An appointment this app booked itself, for another CRM appointment of the same patient.
        self.db.add(Appointments(id=uuid4(), clinic_id=self.clinic.id, pat_id=patient.id, AptNum=501, event_id="other",
                                 status="Scheduled", start_time="10:00", end_time="10:30", date="2026-12-01",
                                 calendar_id="calendar"))
        await self.db.commit()
        self.sent_at = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)  # 09:00 in New York

    async def finding(self, bookings):
        not_found = Finding(NOT_DONE, "The dental system has no appointment for this patient at 2026-12-01 09:00:00")
        return await look_elsewhere_for_patient(
            self.db, self.clinic, not_found, {"patient_id": 12, "chair": 1, "start": "2026-12-01 09:00:00"},
            sent_at=self.sent_at, read_patient_bookings=AsyncMock(return_value=bookings))

    @staticmethod
    def booking(apt_num, entered_at):
        return ChairBooking(appointment_id=apt_num, patient_id=12, start=datetime(2026, 12, 1, 11),
                            end=datetime(2026, 12, 1, 11, 30), entered_at=entered_at)

    async def test_only_nothing_unexplained_means_not_done(self):
        cases = {  # New York times; the booking was sent at 09:00
            "nothing else": ([], NOT_DONE),
            "booked by this app": ([self.booking(501, datetime(2026, 12, 1, 9, 5))], NOT_DONE),
            "entered well before it was sent": ([self.booking(502, datetime(2026, 12, 1, 7, 30))], NOT_DONE),
            "entered since it was sent": ([self.booking(503, datetime(2026, 12, 1, 9, 2))], UNCLEAR),
            "entered within the clock margin": ([self.booking(504, datetime(2026, 12, 1, 8, 30))], UNCLEAR),
            "no entry time": ([self.booking(505, None)], UNCLEAR),
            "could not all be read": (None, UNCLEAR),
        }
        for name, (bookings, outcome) in cases.items():
            with self.subTest(name):
                self.assertEqual((await self.finding(bookings)).outcome, outcome)

    async def test_the_person_is_told_which_appointments_to_look_at(self):
        finding = await self.finding([self.booking(503, datetime(2026, 12, 1, 9, 2))])
        self.assertIn("AptNum 503", finding.evidence)
        self.assertIn("Staff may have moved it", finding.evidence)


class AutomaticPatientTests(ReconciliationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        clinic = clinic_row()
        self.patient = Patients(id=uuid4(), FName="Ada", LName="Lovelace", Gender="F", phone="555", contact_id="c1",
                                clinic_id=clinic.id)
        self.db.add_all([clinic, self.patient])
        await self.db.commit()
        self.patient_id = self.patient.id
        with self.assertRaises(TimeoutError):
            await ExternalOperations(self.db).execute(
                key=f"patient-create:{self.patient_id}", resource_id=self.patient_id, action="patient_create",
                request={"FName": "Ada", "LName": "Lovelace", "Birthdate": "1990-01-02"},
                call=AsyncMock(side_effect=TimeoutError("no answer")))
        self.operation = (await self.db.scalars(select(ExternalOperation))).one()
        await self.make_old(self.operation, by=timedelta(hours=2))

    async def result_of_auto(self):
        [result] = await self.auto()
        operation = await self.db.get(ExternalOperation, self.operation.id, populate_existing=True)
        return result.outcome, operation.state

    async def test_a_patient_number_typed_by_hand_is_taken_exactly_or_refused(self):
        for typed in ("0", "-12", "٣"):
            with self.subTest(typed=typed), self.assertRaisesRegex(InvalidRequest, "PatNum must be"):
                await reconciliation.resolve(self.db, self.operation.id, happened=True, resolved_by="Funmi",
                                             fields={"PatNum": typed})
        await reconciliation.resolve(self.db, self.operation.id, happened=True, resolved_by="Funmi",
                                     fields={"PatNum": "9"})
        self.assertEqual(await ExternalOperations(self.db).confirmed_result(f"patient-create:{self.patient_id}"),
                         {"PatNum": 9})

    async def test_the_patient_found_in_opendental_is_reused(self):
        self.opendental.search_patients.return_value = [
            {"PatNum": 9, "FName": " ada ", "LName": "LOVELACE", "Birthdate": "1990-01-02T00:00:00"}]
        self.assertEqual(await self.result_of_auto(), ("resolved", "succeeded"))
        self.opendental.search_patients.assert_awaited_once_with(last_name="Lovelace", date_of_birth="1990-01-02",
                                                                 offset=0)

    async def test_a_patient_linked_by_a_later_attempt_needs_no_search(self):
        (await self.db.get(Patients, self.patient_id)).pat_num = 9
        await self.db.commit()
        self.assertEqual(await self.result_of_auto(), ("resolved", "succeeded"))
        self.opendental.search_patients.assert_not_awaited()

    async def test_similar_patients_are_left_for_a_person(self):
        self.opendental.search_patients.return_value = [
            {"PatNum": 9, "FName": "Adaline", "LName": "Lovelace", "Birthdate": "1990-01-02"}]
        self.assertEqual(await self.result_of_auto(), ("needs a person", "uncertain"))

    def adalines(self, first, count):
        return [{"PatNum": n, "FName": "Adaline", "LName": "Lovelace", "Birthdate": "1990-01-02"}
                for n in range(first, first + count)]

    async def test_a_second_ada_on_a_later_page_is_left_for_a_person(self):
        ada = {"PatNum": 9, "FName": "Ada", "LName": "Lovelace", "Birthdate": "1990-01-02"}
        self.opendental.search_patients.side_effect = [[ada, *self.adalines(200, 99)], [ada | {"PatNum": 10}]]
        self.assertEqual(await self.result_of_auto(), ("needs a person", "uncertain"))

    async def test_a_search_too_long_to_read_is_left_for_a_person_not_retried_forever(self):
        self.opendental.search_patients.side_effect = lambda **search: self.adalines(200, 100)  # Offset ignored
        [result] = await self.auto()
        self.assertEqual(result.outcome, "needs a person")
        self.assertIn("more patients", result.finding.evidence)

    async def test_no_patient_after_an_hour_allows_a_fresh_attempt(self):
        self.assertEqual(await self.result_of_auto(), ("resolved", "failed"))

    async def test_patient_details_are_encrypted_and_dropped_once_applied(self):
        self.assertNotIn("Lovelace", self.operation.request_encrypted)
        self.opendental.search_patients.return_value = [
            {"PatNum": 9, "FName": "Ada", "LName": "Lovelace", "Birthdate": "1990-01-02"}]
        await self.auto()
        journal = ExternalOperations(self.db)
        await journal.mark_applied(self.operation.operation_key)
        await self.db.commit()
        operation = await self.db.get(ExternalOperation, self.operation.id, populate_existing=True)
        self.assertEqual((operation.state, operation.request_encrypted), ("applied", None))


class StuckActionsWorkerTests(ReconciliationTestCase):
    """The worker runs it all; no command to run (owner, 2026-12-09)."""

    async def asyncSetUp(self):
        await super().asyncSetUp()

        @asynccontextmanager
        async def session():
            yield self.db

        @asynccontextmanager
        async def checks(db):
            yield self.fake_providers_checks

        self.operations_rung, self.wallets_rung = AsyncMock(), AsyncMock()
        for active in (patch.object(stuck_actions, "worker_session", session),
                       patch.object(stuck_actions, "provider_checks", checks),
                       patch.object(sweep_worker, "worker_session", session),
                       patch.object(line_queue, "ring_stuck_operations", self.operations_rung),
                       patch.object(line_queue, "ring_wallet_checks", self.wallets_rung)):
            active.start()
            self.addCleanup(active.stop)

    async def stuck_comm_log(self):
        operation = ExternalOperation(id=uuid4(), operation_key=f"commslog:{uuid4()}:hash", resource_id=uuid4(),
                                      action="commslog", request_hash="hash", state="uncertain")
        self.db.add(operation)
        await self.db.commit()
        await self.make_old(operation, by=timedelta(hours=2))
        return operation.id

    async def test_each_job_settles_only_its_own(self):
        # Review, 2026-12-16: one job asked about the top-ups first, so a slow ToroForge held the
        # dental systems' bookings up behind it. Now two jobs: neither asks the other's provider.
        await self.stuck_comm_log()
        with patch.object(top_up_confirmation, "settle", AsyncMock(return_value={"added": 1})) as top_ups:
            self.assertEqual(await stuck_actions.settle_stuck_operations(), {"status": "settled", "needs a person": 1})
            top_ups.assert_not_awaited()
            self.assertEqual(await stuck_actions.settle_wallet_checks(), {"status": "settled", "top-up added": 1})
        top_ups.assert_awaited_once()
        self.assertEqual(top_ups.await_args.args, (self.db, self.fake_providers_checks.payments))
        self.assertIsNotNone(top_ups.await_args.kwargs["until"])  # bounded

    async def test_top_ups_that_could_not_be_settled_fail_the_wallets_job(self):
        # Review, 2026-12-17: the trouble was logged and the job answered {"status": "settled"}, so
        # the queue showed a job that had done its work while no top-up was added or closed.
        await self.stuck_comm_log()
        with patch.object(top_up_confirmation, "settle", AsyncMock(side_effect=RuntimeError("database gone"))), \
                self.assertLogs("app.infrastructure.workers.stuck_actions", "ERROR") as logs, \
                self.assertRaisesRegex(RuntimeError, "database gone"):
            await stuck_actions.settle_wallet_checks()
        self.assertIn("the wallets' job failed", logs.output[0])
        # It stays in the wallets' job: the dental systems' and CRMs' is another, and settles its own.
        self.assertEqual(await stuck_actions.settle_stuck_operations(), {"status": "settled", "needs a person": 1})

    async def test_the_funding_starts_are_settled_first_and_named_in_the_failure(self):
        settled = AsyncMock(return_value=[SimpleNamespace(outcome="failed"), SimpleNamespace(outcome="failed")])
        with patch.object(reconciliation, "auto_resolve", settled), \
                patch.object(top_up_confirmation, "settle", AsyncMock(side_effect=RuntimeError("database gone"))), \
                self.assertLogs("app.infrastructure.workers.stuck_actions", "ERROR") as logs, \
                self.assertRaises(RuntimeError):
            await stuck_actions.settle_wallet_checks()
        settled.assert_awaited_once()
        self.assertEqual(logs.records[0].funding_starts, {"failed": 2})  # what they came to: in the log line

    async def test_a_job_out_of_time_leaves_the_rest_for_its_next_run(self):
        operation_id = await self.stuck_comm_log()
        self.assertEqual(await stuck_actions.settle_stuck_operations(budget=0), {"status": "settled", "not reached": 1})
        self.assertEqual((await self.db.get(ExternalOperation, operation_id, populate_existing=True)).state, "uncertain")
        self.assertEqual(await stuck_actions.settle_stuck_operations(), {"status": "settled", "needs a person": 1})

    async def test_funding_starts_have_half_the_wallets_time_the_top_ups_all_of_it(self):
        # Review, 2026-12-16: many funding starts could take all of the job's time, the top-ups none.
        funding = AsyncMock(return_value=[])
        with patch.object(reconciliation, "auto_resolve", funding), \
                patch.object(top_up_confirmation, "settle", AsyncMock(return_value={})) as top_ups:
            before = time.monotonic()
            await stuck_actions.settle_wallet_checks(budget=100)
        funding_until, top_ups_until = funding.await_args.kwargs["until"], top_ups.await_args.kwargs["until"]
        self.assertAlmostEqual(top_ups_until - funding_until, 50, delta=1)
        self.assertAlmostEqual(top_ups_until - before, 100, delta=1)

    async def test_the_database_picks_each_run_s_batch_in_turn(self):
        # Review, 2026-12-16: every stuck action was read, with a query each for its clinic.
        first, second = await self.stuck_comm_log(), await self.stuck_comm_log()
        older = await self.db.get(ExternalOperation, first)
        older.created_at = older.created_at - timedelta(minutes=1)
        await self.db.commit()
        [picked] = await reconciliation.due_outcomes(self.db, kinds=reconciliation.OPERATIONS, limit=1)
        self.assertEqual(picked.id, first)  # never asked: the oldest first
        now = datetime.now(timezone.utc)
        older.checked_at, older.next_check_at = now, now - timedelta(seconds=1)
        await self.db.commit()
        [picked] = await reconciliation.due_outcomes(self.db, kinds=reconciliation.OPERATIONS, limit=1)
        self.assertEqual(picked.id, second)  # the one asked least recently
        older.next_check_at = now + timedelta(minutes=5)
        await self.db.commit()
        self.assertEqual([item.id for item in await reconciliation.due_outcomes(
            self.db, kinds=reconciliation.OPERATIONS)], [second])  # not before its time
        self.assertTrue(await reconciliation.any_due(self.db, reconciliation.OPERATIONS))
        self.assertFalse(await reconciliation.any_due(self.db, reconciliation.FUNDING))

    async def test_ones_that_may_still_be_running_never_fill_a_run_s_batch(self):
        # Review, 2026-12-16: never asked, they came first, and were skipped without being noted,
        # so a run's batch full of them never reached the ones overdue behind them.
        overdue = await self.stuck_comm_log()
        now = datetime.now(timezone.utc)
        older = await self.db.get(ExternalOperation, overdue)
        older.checked_at, older.next_check_at = now - timedelta(hours=1), now - timedelta(minutes=1)
        for _ in range(3):
            self.db.add(ExternalOperation(id=uuid4(), operation_key=f"commslog:{uuid4()}:hash", resource_id=uuid4(),
                                          action="commslog", request_hash="hash", state="in_flight"))
        await self.db.commit()
        [picked] = await reconciliation.due_outcomes(self.db, kinds=reconciliation.OPERATIONS, limit=1)
        self.assertEqual(picked.id, overdue)
        self.assertEqual([item.id for item in await reconciliation.due_outcomes(
            self.db, kinds=reconciliation.OPERATIONS)], [overdue])  # the young ones are not due yet

    async def test_a_job_queued_before_the_split_runs_both(self):
        await self.stuck_comm_log()
        with patch.object(top_up_confirmation, "settle", AsyncMock(return_value={"added": 1})):
            self.assertEqual(await stuck_actions._both(),
                             {"status": "settled", "needs a person": 1, "top-up added": 1})

    async def test_the_sweep_rings_each_job_while_it_has_something_stuck(self):
        await sweep_worker._ring_stuck_actions()
        self.operations_rung.assert_not_awaited()  # nothing stuck
        self.wallets_rung.assert_not_awaited()

        operation_id = await self.stuck_comm_log()
        await sweep_worker._ring_stuck_actions()
        self.operations_rung.assert_awaited_once()
        self.wallets_rung.assert_not_awaited()  # nothing of the wallets'

        await reconciliation.resolve(self.db, operation_id, happened=False, resolved_by="Funmi")
        self.operations_rung.reset_mock()
        await sweep_worker._ring_stuck_actions()
        self.operations_rung.assert_not_awaited()  # settled: nothing left
        with patch.object(top_up_confirmation, "any_due", AsyncMock(return_value=True)):
            await sweep_worker._ring_stuck_actions()
        self.wallets_rung.assert_awaited_once()  # a top-up nobody finished paying
        self.operations_rung.assert_not_awaited()

        self.wallets_rung.reset_mock()
        async def funding_only(db, kinds):  # a checkout link that never came back
            return kinds == reconciliation.FUNDING
        with patch.object(reconciliation, "any_due", funding_only):
            await sweep_worker._ring_stuck_actions()
        self.wallets_rung.assert_awaited_once()
        self.operations_rung.assert_not_awaited()

    async def test_one_that_needs_a_person_never_holds_newer_ones_up(self):
        # Review, 2026-12-16: those needing a person were asked first on every run, so a job out of
        # time never reached the newer ones behind them.
        first = await self.stuck_comm_log()
        self.assertEqual(await stuck_actions.settle_stuck_operations(), {"status": "settled", "needs a person": 1})
        noted = await self.db.get(ExternalOperation, first, populate_existing=True)
        self.assertEqual(noted.next_check_at - noted.checked_at, reconciliation.ASK_AGAIN_AFTER["needs a person"])
        newer = await self.stuck_comm_log()
        asked, check = [], self.fake_providers_checks.check

        async def asking(item):
            asked.append(item.id)
            return await check(item)

        with patch.object(self.fake_providers_checks, "check", asking):
            self.assertEqual(await stuck_actions.settle_stuck_operations(), {"status": "settled", "needs a person": 1})
            self.assertEqual(asked, [newer])  # the first waits its hour
            self.assertEqual(await stuck_actions.settle_stuck_operations(), {"status": "settled"})  # both wait
        self.operations_rung.reset_mock()
        await sweep_worker._ring_stuck_actions()
        self.operations_rung.assert_not_awaited()  # nothing due: the job is not rung for nothing
        # An hour on, both due: the one asked longest ago first.
        for operation_id in (first, newer):
            operation = await self.db.get(ExternalOperation, operation_id, populate_existing=True)
            operation.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await self.db.commit()
        self.assertEqual([item.id for item in await reconciliation.due_outcomes(self.db)], [first, newer])
        # Still listed for a person, with when it is asked again.
        self.assertEqual(len(await reconciliation.list_unknown_outcomes(self.db)), 2)

    async def test_a_provider_error_is_asked_again_a_little_later(self):
        operation_id = await self.stuck_comm_log()
        with patch.object(self.fake_providers_checks, "check", AsyncMock(side_effect=RuntimeError("down"))):
            [result] = await reconciliation.auto_resolve(self.db, self.fake_providers_checks)
        self.assertEqual(result.outcome, "error")
        operation = await self.db.get(ExternalOperation, operation_id, populate_existing=True)
        self.assertEqual(operation.next_check_at - operation.checked_at, timedelta(minutes=15))
        self.assertIn("asked again from", result.summary)

    async def test_the_command_has_no_auto_any_more(self):
        from tools import stuck_operations
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            stuck_operations.main(["auto"])



if __name__ == "__main__":
    unittest.main()
