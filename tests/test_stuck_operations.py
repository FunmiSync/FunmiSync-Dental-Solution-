"""Resolving outside actions whose outcome is unknown (SQLite and fake providers only)."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from local_database import close_local_session, local_session
from app.infrastructure.database import reload_expired
from app.infrastructure import line_queue
from app.infrastructure.workers import appointments as sweep_worker, stuck_actions
from app.models.entities import (
    Appointments, Audit_logs, Dso, ExternalOperation, LedgerStatus, OutboundEmail, Patients, PaymentProvider,
    PaymentTransaction, PaymentTransactionStatus, RegisteredClinics, RoleAssignment, RoleType, ScopeType, SyncAlert,
    UserNotification, Users, Wallet, WalletLedgerEntry, WalletStatus, WalletTransfer, WalletTransferStatus, WalletType,
)
from app.schemas.api import AppointmentRequest
from app.security.encryption import decode_json_secret, decode_secret, encrypt_json_secret, encrypt_secret
from app.services import notification_service, reconciliation_service as reconciliation, sync_alerts
from app.services.appointment_service import AppointmentService, OpenDentalSyncError
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.client import OpenDentalNotFoundError
from app.services.audit_logs import FUMISYNC
from app.services.billing.funding_service import ToroForgeFundingService
from app.services.billing import transfer_confirmation
from app.services.billing.wallet_transfer_service import CONFIRMING, ToroForgeWalletTransferService, TransferStillConfirming
from app.services.errors import Conflict, InvalidRequest, NotFound
from app.services.external_operations import ExternalOperations, ReconciliationRequired, stored_request
from app.integrations.practice.ports import ChairBooking
from app.services.reconciliation_checks import NOT_DONE, UNCLEAR, Finding, ProviderChecks, as_utc, look_elsewhere_for_patient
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
        self.caches = [patch(f"app.services.{module}.invalidate_billing_scope")
                       for module in ("billing.wallet_transfer_service", "billing.funding_service", "reconciliation_service")]
        for cache in self.caches:
            cache.start()
            self.addCleanup(cache.stop)
        self.fake_providers_checks = self.fake_providers()

    def fake_providers(self):
        """Read-only provider clients for the automatic checks; tests set what they answer."""
        self.toronet = AsyncMock(return_value=[])
        self.toronet_balance = AsyncMock(return_value="100")  # the treasury's 100.00 USD, as our records say
        self.fiat = AsyncMock(return_value=[])
        self.tns_lookup = AsyncMock(return_value=None)
        self.verify_key = AsyncMock(return_value=False)
        self.opendental = SimpleNamespace(search_patients=AsyncMock(return_value=[]),
                                          get_appointments_in_operatory=AsyncMock(return_value=[]),
                                          get_patient_appointments=AsyncMock(return_value=[]))
        return ProviderChecks(
            self.db, transfers=SimpleNamespace(get_dollar_transactions=self.toronet, get_dollar_balance=self.toronet_balance),
            payments=SimpleNamespace(get_payments_for_address=self.fiat,
                                     client=SimpleNamespace(config=SimpleNamespace(admin="admin", adminpwd="pwd"))),
            tns=SimpleNamespace(get_address_for_name=self.tns_lookup), keystore=SimpleNamespace(verify_key=self.verify_key),
            practice_for=lambda clinic: OpenDentalPractice(self.opendental))

    async def auto(self, **options):
        return await reconciliation.auto_resolve(self.db, self.fake_providers_checks, **options)

    async def make_old(self, row, by=timedelta(hours=1)):
        # Pretend the row was created a while ago, past the "may still be running" window.
        row.created_at = datetime.now(timezone.utc) - by
        await self.db.commit()

    async def audit_actions(self):
        return [row.action for row in (await self.db.scalars(select(Audit_logs))).all()]


class TransferTestCase(ReconciliationTestCase):
    """Bright Smiles' treasury sends to Test, one of its clinics. Tola owns the DSO; Bisi, a manager
    on its team, sends the money. ToroForge never answers unless a test says it does."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tola = Users(id=uuid4(), full_name="Tola", email="tola@dso.example", password="unused")
        self.bisi = Users(id=uuid4(), full_name="Bisi", email="bisi@dso.example", password="unused")
        dso = Dso(id=uuid4(), name="Bright Smiles", user_id=self.tola.id)
        self.dso_id = dso.id
        clinic = clinic_row(dso_id=self.dso_id)
        self.clinic_id = clinic.id
        self.sender = Wallet(id=uuid4(), dso_id=self.dso_id, wallet_type=WalletType.DSO_TREASURY, status=WalletStatus.ACTIVE,
                             currency="USD", cached_balance_minor=10000, external_wallet_address="0xsender",
                             external_wallet_password_encrypted=encrypt_secret("password"))
        self.receiver = Wallet(id=uuid4(), clinic_id=self.clinic_id, dso_id=self.dso_id, wallet_type=WalletType.CLINIC,
                               status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0,
                               external_wallet_address="0xreceiver")
        self.db.add_all([self.tola, self.bisi, dso, clinic, self.sender, self.receiver])
        self.db.add_all([RoleAssignment(id=uuid4(), user_id=user.id, scope_type=ScopeType.DSO, role=role, dso_id=dso.id)
                         for user, role in ((self.tola, RoleType.ADMIN), (self.bisi, RoleType.MANAGER))])
        await self.db.commit()
        self.client = SimpleNamespace(make_inter_wallet_transfer=AsyncMock(side_effect=TimeoutError("no answer")))
        self.service = ToroForgeWalletTransferService(self.db, self.client)
        self.booked = AsyncMock()       # the worker's next look, booked in Redis
        self.emails_rung = AsyncMock()  # the worker sending the emails waiting in Postgres
        for active in (patch.object(line_queue, "ring_transfer_check", self.booked),
                       patch.object(line_queue, "ring_account_emails", self.emails_rung),
                       patch.object(sync_alerts, "invalidate_dso_clinic_list_cache", AsyncMock())):
            active.start()
            self.addCleanup(active.stop)

    async def send(self, key="first", clinic_id=None):
        return await self.service.transfer_from_dso_to_clinic(dso_id=self.dso_id, clinic_id=clinic_id or self.clinic_id,
                                                              amount="25", currency="USD", idempotency_key=key,
                                                              initiated_by_user_id=self.bisi.id)

    async def stuck_transfer(self):
        answer = await self.send()
        self.assertEqual((answer["status"], answer["message"]), ("pending", CONFIRMING))
        self.transfer_id = UUID(answer["wallet_transfer_id"])
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        return item

    async def balances(self):
        await self.db.refresh(self.sender)
        await self.db.refresh(self.receiver)
        return self.sender.cached_balance_minor, self.receiver.cached_balance_minor

    def toroforge_answers(self, txid):
        self.client.make_inter_wallet_transfer.side_effect = None
        self.client.make_inter_wallet_transfer.return_value = {"result": True, "data": [{"TX_ID": txid}]}

    async def transfer(self, transfer_id=None):
        return await self.db.get(WalletTransfer, transfer_id or self.transfer_id, populate_existing=True)

    async def confirm(self, transfer_id=None):
        """One of the worker's looks at Toronet."""
        return await transfer_confirmation.check(self.db, transfer_id or self.transfer_id, self.fake_providers_checks)

    async def all_older(self, by):
        """Every transfer and journal entry, sent `by` ago."""
        then = datetime.now(timezone.utc) - by
        for row in [*(await self.db.scalars(select(WalletTransfer))).all(),
                    *(await self.db.scalars(select(ExternalOperation))).all()]:
            if getattr(row, "next_check_at", None) is not None:  # its booked look moves back with it
                row.next_check_at = as_utc(row.next_check_at) - (as_utc(row.created_at) - then)
            row.created_at = then
        await self.db.commit()
        self.started = datetime.now(timezone.utc) - by

    async def notices(self):
        return sorted((row.user_id, row.kind, row.message) for row in (await self.db.scalars(select(UserNotification))).all())

    async def emails(self):
        rows = (await self.db.scalars(select(OutboundEmail).order_by(OutboundEmail.to_email))).all()
        return [(row.to_email, row.kind, decode_json_secret(row.data)["state"]) for row in rows]

    async def alerts(self, code):
        return [(row.audience, row.resolved_at is None) for row in (await self.db.scalars(
            select(SyncAlert).where(SyncAlert.code == code))).all()]

    def told(self, words):
        """The notice each of the DSO's team has: Tola and Bisi."""
        return sorted((user.id, transfer_confirmation.NOTICE, words) for user in (self.tola, self.bisi))

    def emailed(self, state):
        return [("bisi@dso.example", "transfer_update", state), ("tola@dso.example", "transfer_update", state)]


ARRIVED_WORDS = "Your transfer of 25.00 USD to Test arrived. ToroForge took longer than usual to confirm it."
NOT_SENT_WORDS = ("Your transfer of 25.00 USD to Test was not sent: ToroForge shows the money never left the treasury. "
                  "You can send it again.")
CHECKING_WORDS = ("Your transfer of 25.00 USD to Test is still being confirmed with ToroForge, and our team is checking "
                  "it. Its amount stays set aside in the treasury until then.")
ARRIVED_LATE_WORDS = ("Your transfer of 25.00 USD to Test, marked as not sent, arrived after all. If you sent it again, "
                      "Test received it twice: check its balance.")


class TransferResolutionTests(TransferTestCase):
    """Our team settles one by hand (tools.stuck_operations resolve) when the worker cannot."""

    async def test_listing_shows_what_to_look_for_and_only_that_clinic_waits(self):
        item = await self.stuck_transfer()
        self.assertEqual((item.kind, item.action, item.state), ("operation", "wallet_transfer", "uncertain"))
        self.assertEqual(item.context["amount"], "25.00 USD")
        self.assertEqual((item.context["from"], item.context["to"]), ("0xsender", "0xreceiver"))
        self.assertFalse(item.may_still_be_running)
        self.assertIn("ToroForge", item.where_to_check)
        with self.assertRaisesRegex(TransferStillConfirming, "25.00 USD to Test is still being confirmed"):
            await self.send(key="second")

    async def test_money_that_moved_is_posted_once_and_the_clinic_can_be_sent_to_again(self):
        item = await self.stuck_transfer()
        summary = await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi",
                                               note="seen in ToroForge", fields={"TX_ID": "TX-CONFIRMED"})
        await transfer_confirmation.settled_by_hand(self.db, item.id)
        self.assertIn("completed", summary)
        self.assertEqual(await self.balances(), (7500, 2500))
        transfer = await self.transfer()
        self.assertEqual((transfer.status, transfer.external_transaction_id),
                         (WalletTransferStatus.COMPLETED, "TX-CONFIRMED"))
        self.assertEqual((await self.db.scalars(select(ExternalOperation))).one().state, "applied")
        self.assertIn("operator_resolved_happened", await self.audit_actions())
        self.assertEqual(await self.notices(), self.told(ARRIVED_WORDS))  # the DSO hears, as from the worker
        self.assertEqual(await self.emails(), self.emailed(transfer_confirmation.ARRIVED))

        self.toroforge_answers("TX-NEXT")
        self.assertEqual((await self.send(key="second"))["status"], "completed")
        self.assertEqual(self.client.make_inter_wallet_transfer.await_count, 2)  # the resolved one was never re-sent
        self.assertEqual(await self.balances(), (5000, 5000))

    async def test_money_that_did_not_move_is_closed_and_a_new_transfer_works(self):
        item = await self.stuck_transfer()
        summary = await reconciliation.resolve(self.db, item.id, happened=False, resolved_by="Funmi",
                                               note="no transaction in ToroForge")
        await transfer_confirmation.settled_by_hand(self.db, item.id)
        self.assertIn("not sent", summary)
        self.assertEqual(await self.balances(), (10000, 0))
        self.assertEqual((await self.transfer()).status, WalletTransferStatus.FAILED)
        self.assertEqual({entry.status for entry in (await self.db.scalars(select(WalletLedgerEntry))).all()},
                         {LedgerStatus.FAILED})
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])
        self.assertIn("operator_resolved_not_done", await self.audit_actions())
        failed = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "transfer_failed"))).one()
        self.assertEqual((failed.actor_name, failed.status), ("FumiSync support", "failed"))
        self.assertEqual(await self.notices(), self.told(NOT_SENT_WORDS))

        self.toroforge_answers("TX-RETRY")
        self.assertEqual((await self.send(key="retry"))["status"], "completed")
        self.assertEqual(await self.balances(), (7500, 2500))

    async def test_a_confirmed_transfer_needs_its_transaction_id_and_cannot_be_resolved_twice(self):
        item = await self.stuck_transfer()
        with self.assertRaisesRegex(InvalidRequest, "TX_ID"):
            await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi")
        await self.db.rollback()
        await reconciliation.resolve(self.db, item.id, happened=False, resolved_by="Funmi")
        with self.assertRaisesRegex(Conflict, "already"):
            await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi", fields={"TX_ID": "X"})

    async def test_one_the_worker_could_not_tell_closes_our_alert_once_settled_by_hand(self):
        item = await self.stuck_transfer()
        await self.all_older(timedelta(hours=2))
        self.toronet_balance.return_value = "75"  # not what our records expect: a person must look
        self.assertEqual(await self.confirm(), transfer_confirmation.NEEDS_PERSON)
        self.assertEqual(await self.alerts(transfer_confirmation.UNCONFIRMED_ALERT), [("internal", True)])

        await reconciliation.resolve(self.db, item.id, happened=True, resolved_by="Funmi", fields={"TX_ID": "TX-SEEN"})
        await transfer_confirmation.settled_by_hand(self.db, item.id)
        self.assertEqual(await self.alerts(transfer_confirmation.UNCONFIRMED_ALERT), [("internal", False)])
        self.assertEqual(await self.notices(), sorted(self.told(CHECKING_WORDS) + self.told(ARRIVED_WORDS)))

    async def test_the_resolve_command_tells_the_dso(self):
        from tools import stuck_operations
        item = await self.stuck_transfer()

        @asynccontextmanager
        async def session():
            yield self.db
        args = SimpleNamespace(id=item.id, happened=False, by="Funmi", note="no line on Toronet", set=None, force=False)
        with patch.object(stuck_operations, "AsyncSessionLocal", session), patch("builtins.print"):
            self.assertEqual(await stuck_operations.run_resolve(args), 0)
        self.assertEqual(await self.notices(), self.told(NOT_SENT_WORDS))
        self.assertEqual(await self.emails(), self.emailed(transfer_confirmation.NOT_SENT))

    async def test_settling_anything_else_by_hand_tells_no_dso(self):
        operation = ExternalOperation(id=uuid4(), operation_key=f"commslog:{uuid4()}:hash", resource_id=uuid4(),
                                      action="commslog", request_hash="hash", state="uncertain")
        self.db.add(operation)
        await self.db.commit()
        await reconciliation.resolve(self.db, operation.id, happened=False, resolved_by="Funmi")
        for item_id in (operation.id, uuid4()):
            await transfer_confirmation.settled_by_hand(self.db, item_id)
        self.assertEqual(await self.notices(), [])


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
        self.wallet = Wallet(id=uuid4(), clinic_id=uuid4(), wallet_type=WalletType.CLINIC, status=WalletStatus.ACTIVE,
                             external_wallet_address="0xabc", kyc_verified=True, currency="USD", cached_balance_minor=0)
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


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------------- automatic checks

def toronet_record(tx_hash, value, at, *, sender="0xsender", receiver="0xreceiver"):
    return {"EV_Hash": tx_hash, "EV_Contract": "dollarclientContract", "EV_Event": "Transfer", "EV_From": sender,
            "EV_To": receiver, "EV_Value": value, "EV_Time": at.strftime("%Y-%m-%dT%H:%M:%S.000Z")}


class TransferConfirmationTests(TransferTestCase):
    """The worker's looks at Toronet (billing.transfer_confirmation), owner 2026-12-09."""

    async def stuck_for(self, age):
        item = await self.stuck_transfer()
        await self.all_older(age)
        return item

    async def test_a_timeout_books_the_first_look_a_minute_on(self):
        await self.stuck_transfer()
        transfer = await self.transfer()
        # The database keeps the time it was saved to the second.
        self.assertAlmostEqual(as_utc(transfer.next_check_at) - as_utc(transfer.created_at), timedelta(minutes=1),
                               delta=timedelta(seconds=2))
        self.booked.assert_awaited_once()
        self.assertEqual((self.booked.await_args.args, as_utc(self.booked.await_args.kwargs["at"])),
                         ((transfer.id,), as_utc(transfer.next_check_at)))

    async def test_a_transfer_toronet_shows_once_is_posted_and_the_dso_told(self):
        await self.stuck_for(timedelta(minutes=2))
        self.toronet.return_value = [toronet_record("0xhash", 25.0, self.started + timedelta(seconds=3)),
                                     toronet_record("0xolder", 25.0, self.started - timedelta(days=1))]
        self.assertEqual(await self.confirm(), transfer_confirmation.ARRIVED)
        self.assertEqual(await self.balances(), (7500, 2500))
        transfer = await self.transfer()
        self.assertEqual((transfer.status, transfer.external_transaction_id), (WalletTransferStatus.COMPLETED, "0xhash"))
        self.toronet.assert_awaited_once_with(address="0xsender", count=100)
        self.toronet_balance.assert_not_awaited()  # the line itself is the proof
        audit = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "operator_resolved_happened"))).one()
        details = decode_json_secret(audit.details["encrypted"])
        self.assertEqual(details["resolved_by"], "automatic check")
        self.assertIn("0xhash", details["note"])
        reached = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "transfer_completed"))).one()
        self.assertEqual((reached.actor_name, reached.summary), ("FumiSync (automatic)", "25.00 USD reached Test"))
        self.assertEqual(await self.notices(), self.told(ARRIVED_WORDS))
        bell = await notification_service.list_notifications(self.db, user_id=self.bisi.id, unread_only=False, limit=10)
        self.assertEqual([(item.kind, item.clinic_name, item.dso_id, item.message) for item in bell.items],
                         [("transfer_update", "Test", self.dso_id, ARRIVED_WORDS)])
        self.assertEqual(await self.emails(), self.emailed(transfer_confirmation.ARRIVED))
        self.emails_rung.assert_awaited()
        self.assertEqual(await self.alerts(transfer_confirmation.UNCONFIRMED_ALERT), [])  # nobody was needed

    async def test_not_sent_takes_an_hour_and_the_treasury_still_holding_the_money(self):
        await self.stuck_for(timedelta(minutes=3))
        self.assertEqual(await self.confirm(), transfer_confirmation.WAITING_STILL)
        transfer = await self.transfer()
        self.assertEqual(transfer.status, WalletTransferStatus.PENDING)
        self.assertEqual(as_utc(transfer.next_check_at), as_utc(transfer.created_at) + timedelta(minutes=5))
        self.toronet_balance.assert_not_awaited()
        self.assertEqual(await self.notices(), [])  # nothing to tell yet

        await self.all_older(timedelta(hours=2))
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.toronet_balance.assert_awaited_once_with(address="0xsender")
        transfer = await self.transfer()
        self.assertEqual((transfer.status, transfer.failure_reason),
                         (WalletTransferStatus.FAILED, reconciliation.NOT_SENT_AT_TOROFORGE))
        self.assertEqual(await self.balances(), (10000, 0))
        failed = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "transfer_failed"))).one()
        self.assertEqual(failed.actor_name, "FumiSync (automatic)")  # the app on its own, not our team
        self.assertEqual(await self.notices(), self.told(NOT_SENT_WORDS))
        self.assertEqual(await self.emails(), self.emailed(transfer_confirmation.NOT_SENT))

        self.toroforge_answers("TX-AGAIN")
        self.assertEqual((await self.send(key="again"))["status"], "completed")

    async def test_a_balance_that_does_not_add_up_is_for_a_person_told_once(self):
        await self.stuck_for(timedelta(hours=2))
        for balance in ("75", "not a number", None):
            with self.subTest(balance=balance):
                self.toronet_balance.return_value = balance
                self.assertEqual(await self.confirm(), transfer_confirmation.NEEDS_PERSON)
                transfer = await self.transfer()
                self.assertEqual(transfer.status, WalletTransferStatus.PENDING)  # nothing guessed
                self.assertGreater(as_utc(transfer.next_check_at), datetime.now(timezone.utc) + timedelta(minutes=29))
        # Told once: the DSO, its sender and owner, and our team; the looks go on every 30 minutes.
        self.assertEqual(await self.notices(), self.told(CHECKING_WORDS))
        self.assertEqual(await self.emails(), self.emailed(transfer_confirmation.CHECKING))
        self.assertEqual(await self.alerts(transfer_confirmation.UNCONFIRMED_ALERT), [("internal", True)])

        self.toronet_balance.return_value = "100"
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.assertEqual(await self.alerts(transfer_confirmation.UNCONFIRMED_ALERT), [("internal", False)])
        self.assertEqual(await self.notices(), sorted(self.told(CHECKING_WORDS) + self.told(NOT_SENT_WORDS)))

    async def second_clinic(self):
        clinic = clinic_row(dso_id=self.dso_id)
        clinic.clinic_name, clinic.clinic_number = "Second", 2
        self.db.add_all([clinic, Wallet(id=uuid4(), clinic_id=clinic.id, dso_id=self.dso_id, wallet_type=WalletType.CLINIC,
                                        status=WalletStatus.ACTIVE, currency="USD", cached_balance_minor=0,
                                        external_wallet_address="0xsecond")])
        await self.db.commit()
        return clinic.id

    async def test_another_transfer_still_being_confirmed_is_counted_when_toronet_shows_it(self):
        await self.stuck_transfer()
        other = UUID((await self.send(key="other", clinic_id=await self.second_clinic()))["wallet_transfer_id"])
        await self.all_older(timedelta(hours=2))
        other_line = [toronet_record("0xother", 25.0, self.started + timedelta(seconds=2), receiver="0xsecond")]
        cases = (  # (Toronet's lines, its balance, what the first transfer comes to)
            ([], "100", NOT_DONE),               # neither moved
            (other_line, "75", NOT_DONE),        # only the other did
            (other_line, "100", UNCLEAR),        # the other moved, yet the treasury holds it all
            (other_line * 2, "75", UNCLEAR),     # which line is the other's?
        )
        item = await reconciliation.transfer_item(self.db, await self.transfer())
        for lines, balance, outcome in cases:
            with self.subTest(lines=len(lines), balance=balance):
                self.toronet.return_value, self.toronet_balance.return_value = lines, balance
                self.assertEqual((await self.fake_providers_checks.check(item)).outcome, outcome)
        self.assertEqual((await self.transfer(other)).status, WalletTransferStatus.PENDING)

    async def test_a_transfer_sent_before_the_history_toronet_returned_is_for_a_person(self):
        await self.stuck_transfer()
        other = UUID((await self.send(key="other", clinic_id=await self.second_clinic()))["wallet_transfer_id"])
        await self.all_older(timedelta(hours=2))
        (await self.transfer(other)).created_at = datetime.now(timezone.utc) - timedelta(hours=3)
        await self.db.commit()
        # A full page of lines, all since the other was sent: whether it moved cannot be seen.
        self.toronet.return_value = [toronet_record(f"0x{n}", 1.0, self.started - timedelta(minutes=30),
                                                    receiver="0xelse") for n in range(100)]
        item = await reconciliation.transfer_item(self.db, await self.transfer())
        self.assertEqual((await self.fake_providers_checks.check(item)).outcome, UNCLEAR)

    async def test_an_email_goes_to_someone_no_longer_active_never(self):
        await self.stuck_for(timedelta(hours=2))
        self.bisi.is_active = False  # who sent it has left
        await self.db.commit()
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.assertEqual(await self.emails(), [("tola@dso.example", "transfer_update", "not_sent")])

    async def test_the_owner_who_sent_it_is_emailed_once(self):
        await self.stuck_for(timedelta(hours=2))
        (await self.transfer()).initiated_by_user_id = self.tola.id
        await self.db.commit()
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.assertEqual(await self.emails(), [("tola@dso.example", "transfer_update", "not_sent")])

    async def test_the_general_sweep_leaves_transfers_to_their_own_looks(self):
        await self.stuck_for(timedelta(hours=2))
        self.toronet.return_value = [toronet_record("0xhash", 25.0, self.started + timedelta(seconds=3))]
        self.assertEqual(await self.auto(), [])
        self.toronet.assert_not_awaited()
        self.assertEqual((await self.transfer()).status, WalletTransferStatus.PENDING)

    async def test_near_matches_and_duplicates_are_left_for_a_person(self):
        await self.stuck_for(timedelta(hours=2))
        soon = self.started + timedelta(seconds=5)
        cases = {
            "different amount": [toronet_record("0xa", 24.99, soon)],
            "two matches": [toronet_record("0xa", 25.0, soon), toronet_record("0xb", 25, soon)],
            "fractional cents": [toronet_record("0xa", 25.004, soon)],
            "unreadable time": [toronet_record("0xa", 25.0, soon) | {"EV_Time": "yesterday"}],
            "history cut off": [toronet_record(f"0x{n}", 1.0, soon, receiver="0xother") for n in range(100)],
        }
        for case, records in cases.items():
            with self.subTest(case):
                self.toronet.return_value = records
                self.assertEqual(await self.confirm(), transfer_confirmation.NEEDS_PERSON)
                self.assertEqual((await self.transfer()).status, WalletTransferStatus.PENDING)
        self.toronet_balance.assert_not_awaited()  # a line to the clinic is never explained away by a balance

    async def test_a_transaction_already_used_by_another_transfer_is_not_reused(self):
        await self.stuck_for(timedelta(hours=2))
        self.db.add(WalletTransfer(id=uuid4(), from_wallet_id=self.sender.id, to_wallet_id=self.receiver.id,
                                   amount_minor=2500, currency="USD", status=WalletTransferStatus.COMPLETED,
                                   external_transaction_id="0xused", idempotency_key="earlier"))
        await self.db.commit()
        self.toronet.return_value = [toronet_record("0xused", 25.0, self.started + timedelta(seconds=1))]
        self.assertEqual(await self.confirm(), transfer_confirmation.NEEDS_PERSON)

    async def test_toronet_not_answering_waits_for_the_next_look(self):
        await self.stuck_for(timedelta(hours=2))
        self.toronet.side_effect = TimeoutError("Toronet is down")
        self.assertEqual(await self.confirm(), transfer_confirmation.WAITING_STILL)
        transfer = await self.transfer()
        self.assertEqual(transfer.status, WalletTransferStatus.PENDING)
        self.assertIsNotNone(transfer.next_check_at)
        self.assertEqual(await self.notices(), [])  # an outage is not a question for a person

    async def test_a_settled_transfer_is_not_looked_at_again(self):
        await self.stuck_for(timedelta(hours=2))
        self.toronet.return_value = [toronet_record("0xhash", 25.0, self.started + timedelta(seconds=3))]
        self.assertEqual(await self.confirm(), transfer_confirmation.ARRIVED)
        self.toronet.reset_mock()
        self.assertEqual(await self.confirm(), transfer_confirmation.SETTLED)
        self.assertEqual(await self.confirm(uuid4()), transfer_confirmation.SETTLED)
        self.toronet.assert_not_awaited()
        self.assertEqual(len(await self.notices()), 2)  # told once

    async def test_the_request_is_kept_encrypted_while_the_outcome_is_unknown(self):
        item = await self.stuck_transfer()
        operation = await self.db.get(ExternalOperation, item.id)
        self.assertEqual(stored_request(operation), {"to": str(self.receiver.id), "amount_minor": 2500, "currency": "USD"})
        self.assertNotIn("2500", operation.request_encrypted)


class CheckScheduleTests(TransferTestCase):
    def test_looks_at_1_2_5_10_20_and_30_minutes_then_every_30(self):
        sent = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
        for after, expected in ((0, 1), (0.5, 1), (1, 2), (4, 5), (9, 10), (19, 20), (29.9, 30)):
            with self.subTest(minutes=after):
                self.assertEqual(transfer_confirmation.next_check(sent, sent + timedelta(minutes=after)),
                                 sent + timedelta(minutes=expected))
        for after in (30, 95, 600):
            now = sent + timedelta(minutes=after)
            self.assertEqual(transfer_confirmation.next_check(sent, now), now + timedelta(minutes=30))

    async def test_due_lists_pending_transfers_whose_look_is_due_or_was_never_booked(self):
        await self.stuck_transfer()
        transfer, now = await self.transfer(), datetime.now(timezone.utc)
        cases = (  # (status, next look, sent ago, due)
            (WalletTransferStatus.PENDING, now - timedelta(seconds=1), timedelta(minutes=2), True),
            (WalletTransferStatus.PENDING, now + timedelta(minutes=1), timedelta(minutes=2), False),
            (WalletTransferStatus.PENDING, None, timedelta(seconds=30), False),  # its first look is booked
            (WalletTransferStatus.PENDING, None, timedelta(minutes=2), True),    # Redis lost the booking
            (WalletTransferStatus.COMPLETED, now - timedelta(minutes=1), timedelta(minutes=2), False),
            (WalletTransferStatus.FAILED, None, timedelta(minutes=2), False),
        )
        for status, next_check_at, sent_ago, expected in cases:
            with self.subTest(status=status.value, next_check_at=next_check_at, sent_ago=sent_ago):
                transfer.status, transfer.next_check_at, transfer.created_at = status, next_check_at, now - sent_ago
                await self.db.commit()
                self.assertEqual(await transfer_confirmation.due(self.db, now=now), [transfer.id] if expected else [])

    async def test_watched_lists_transfers_closed_as_not_sent_within_a_day(self):
        await self.stuck_transfer()
        transfer, now = await self.transfer(), datetime.now(timezone.utc)
        cases = (  # (status, why it failed, sent ago, watched)
            (WalletTransferStatus.FAILED, reconciliation.NOT_SENT_AT_TOROFORGE, timedelta(hours=24), True),
            (WalletTransferStatus.FAILED, reconciliation.NOT_SENT_AT_TOROFORGE, timedelta(hours=26), False),
            (WalletTransferStatus.FAILED, "Refused by ToroForge", timedelta(hours=2), False),  # ToroForge said no
            (WalletTransferStatus.PENDING, None, timedelta(hours=2), False),
        )
        for status, reason, sent_ago, expected in cases:
            with self.subTest(reason=reason, sent_ago=sent_ago):
                transfer.status, transfer.failure_reason, transfer.created_at = status, reason, now - sent_ago
                await self.db.commit()
                self.assertEqual([row.id for row in await transfer_confirmation.watched(self.db, now=now)],
                                 [transfer.id] if expected else [])


class LateArrivalTests(TransferTestCase):
    """A transfer closed as not sent is watched for a day, in case Toronet shows it after all."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.stuck_transfer()
        await self.all_older(timedelta(hours=2))
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.toronet.reset_mock()

    async def watch(self):
        return await transfer_confirmation.watch_late(self.db, self.fake_providers_checks)

    async def test_one_that_arrives_after_all_is_posted_and_everyone_told(self):
        self.toronet.return_value = [toronet_record("0xlate", 25.0, self.started + timedelta(minutes=3))]
        self.assertEqual(await self.watch(), 1)
        transfer = await self.transfer()
        self.assertEqual((transfer.status, transfer.external_transaction_id, transfer.failure_reason),
                         (WalletTransferStatus.COMPLETED, "0xlate", None))
        self.assertEqual(await self.balances(), (7500, 2500))
        self.assertEqual({entry.status for entry in (await self.db.scalars(select(WalletLedgerEntry))).all()},
                         {LedgerStatus.POSTED})
        late = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "transfer_arrived_late"))).one()
        self.assertEqual((late.actor_name, late.summary),
                         ("FumiSync (automatic)", "25.00 USD reached Test after it was marked not sent"))
        self.assertEqual(await self.notices(), sorted(self.told(NOT_SENT_WORDS) + self.told(ARRIVED_LATE_WORDS)))
        self.assertIn(("tola@dso.example", "transfer_update", transfer_confirmation.ARRIVED_LATE), await self.emails())
        self.assertEqual(await self.alerts(transfer_confirmation.ARRIVED_LATE_ALERT), [("internal", True)])
        self.assertEqual(await transfer_confirmation.watched(self.db), [])
        self.assertEqual(await self.watch(), 0)  # posted once

    async def test_the_resend_holds_its_own_line_so_it_is_never_taken_for_the_late_one(self):
        self.toroforge_answers("0xresend")
        self.assertEqual((await self.send(key="again"))["status"], "completed")
        self.toronet.return_value = [toronet_record("0xresend", 25.0, datetime.now(timezone.utc))]
        self.assertEqual(await self.watch(), 0)
        self.assertEqual((await self.transfer()).status, WalletTransferStatus.FAILED)
        self.assertEqual(await self.alerts(transfer_confirmation.ARRIVED_LATE_ALERT), [])

    async def test_it_waits_while_a_resend_to_the_clinic_is_being_confirmed(self):
        await self.send(key="again")  # ToroForge does not answer this one either
        self.toronet.return_value = [toronet_record("0xlate", 25.0, self.started + timedelta(minutes=3))]
        self.assertEqual(await self.watch(), 0)
        self.toronet.assert_not_awaited()  # the line could be either: the resend is settled first
        self.assertEqual((await self.transfer()).status, WalletTransferStatus.FAILED)

    async def test_two_lines_alike_alert_our_team_and_change_nothing(self):
        soon = self.started + timedelta(minutes=3)
        self.toronet.return_value = [toronet_record("0xa", 25.0, soon), toronet_record("0xb", 25.0, soon)]
        self.assertEqual(await self.watch(), 0)
        self.assertEqual(((await self.transfer()).status, await self.balances()), (WalletTransferStatus.FAILED, (10000, 0)))
        self.assertEqual(await self.alerts(transfer_confirmation.ARRIVED_LATE_ALERT), [("internal", True)])

    async def test_one_that_no_longer_fits_the_balances_is_left_for_our_team(self):
        self.sender.cached_balance_minor = 1000  # spent meanwhile: 25.00 cannot be taken from it
        await self.db.commit()
        self.toronet.return_value = [toronet_record("0xlate", 25.0, self.started + timedelta(minutes=3))]
        self.assertEqual(await self.watch(), 0)
        self.assertEqual(((await self.transfer()).status, await self.balances()), (WalletTransferStatus.FAILED, (1000, 0)))
        alert = (await self.db.scalars(select(SyncAlert).where(
            SyncAlert.code == transfer_confirmation.ARRIVED_LATE_ALERT))).one()
        self.assertIn("not recorded", alert.message)

    async def test_nothing_on_toronet_and_toronet_down_change_nothing(self):
        self.assertEqual(await self.watch(), 0)
        self.toronet.side_effect = TimeoutError("Toronet is down")
        self.assertEqual(await self.watch(), 0)
        self.assertEqual((await self.transfer()).status, WalletTransferStatus.FAILED)
        self.assertEqual(await self.alerts(transfer_confirmation.ARRIVED_LATE_ALERT), [])


class InterruptedTransferTests(TransferTestCase):
    """The worker stopped part-way through a transfer. Each pending transfer is found by the sweep
    (transfer_confirmation.due) and settled from its journal or Toronet, never left with no way out."""

    async def stop_after_the_first_save(self):
        from sqlalchemy.ext.asyncio import AsyncSession
        real_commit = AsyncSession.commit

        async def then_stop(session):
            await real_commit(session)
            raise SystemExit("worker stopped")
        with patch.object(AsyncSession, "commit", then_stop), self.assertRaises(SystemExit):
            await self.send()
        await self.db.rollback()
        self.transfer_id = (await self.db.scalars(select(WalletTransfer.id))).one()

    async def journal(self):
        return (await self.db.scalars(select(ExternalOperation).execution_options(populate_existing=True))).all()

    async def unfinished(self, journal_state):
        """A pending transfer whose journal entry is missing (older code saved the transfer
        first), or records an outcome the worker stopped before applying."""
        await self.stop_after_the_first_save()
        [operation] = await self.journal()
        if journal_state is None:
            await self.db.delete(operation)
        else:
            operation.state = journal_state
            if journal_state == "succeeded":
                operation.result_encrypted = encrypt_json_secret({"result": True, "data": [{"TX_ID": "TX-JOURNAL"}]})
        await self.db.commit()
        await self.all_older(timedelta(hours=2))

    async def test_a_transfer_and_its_journal_entry_are_saved_together(self):
        await self.stop_after_the_first_save()
        self.client.make_inter_wallet_transfer.assert_not_awaited()
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        self.assertEqual((item.kind, item.action, item.state), ("operation", "wallet_transfer", "in_flight"))
        self.assertIsNone((await self.transfer()).next_check_at)  # never booked: the sweep finds it

        await self.all_older(timedelta(minutes=5))
        self.assertEqual(await transfer_confirmation.due(self.db), [self.transfer_id])
        self.assertEqual(await self.confirm(), transfer_confirmation.WAITING_STILL)  # it may still be running
        self.toronet.assert_not_awaited()

        await self.all_older(timedelta(hours=2))  # nothing on Toronet, the money still there: closed
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.toroforge_answers("TX-NEXT")
        self.assertEqual((await self.send(key="second"))["status"], "completed")

    async def test_a_pending_transfer_with_no_journal_entry_is_settled_from_toronet(self):
        await self.unfinished(None)
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        self.assertEqual((item.kind, item.action), ("unfinished_transfer", "wallet_transfer"))
        self.assertEqual(item.context["amount"], "25.00 USD")
        self.toronet.return_value = [toronet_record("0xhash", 25.0, self.started + timedelta(seconds=3))]
        self.assertEqual(await self.confirm(), transfer_confirmation.ARRIVED)
        self.assertEqual(await self.balances(), (7500, 2500))
        transfer = await self.transfer()
        self.assertEqual((transfer.status, transfer.external_transaction_id), (WalletTransferStatus.COMPLETED, "0xhash"))

    async def test_a_transfer_toroforge_confirmed_but_never_posted_is_posted_from_the_journal(self):
        await self.unfinished("succeeded")
        [item] = await reconciliation.list_unknown_outcomes(self.db)
        self.assertEqual(item.kind, "unfinished_transfer")
        with self.assertRaisesRegex(Conflict, "journal"):  # the journal knows: no one can say otherwise
            await reconciliation.resolve(self.db, item.id, happened=False, resolved_by="Funmi")
        await self.db.rollback()
        self.assertEqual(await self.confirm(), transfer_confirmation.ARRIVED)
        self.toronet.assert_not_awaited()
        self.assertEqual(await self.balances(), (7500, 2500))
        self.assertEqual((await self.transfer()).external_transaction_id, "TX-JOURNAL")

    async def test_a_transfer_toroforge_refused_but_never_closed_is_closed_and_the_clinic_can_be_sent_to(self):
        await self.unfinished("failed")
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.toronet.assert_not_awaited()
        self.assertEqual(((await self.transfer()).status, await self.balances()), (WalletTransferStatus.FAILED, (10000, 0)))
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])
        failed = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "transfer_failed"))).one()
        self.assertEqual((failed.actor_name, failed.summary),
                         ("FumiSync (automatic)", "Sending 25.00 USD to Test failed: Refused by ToroForge"))
        self.assertEqual(await transfer_confirmation.watched(self.db), [])  # ToroForge said no: nothing to watch
        self.toroforge_answers("TX-NEXT")
        self.assertEqual((await self.send(key="second"))["status"], "completed")


class StuckActionsWorkerTests(TransferTestCase):
    """The worker runs it all; no command to run (owner, 2026-12-09)."""

    async def asyncSetUp(self):
        await super().asyncSetUp()

        @asynccontextmanager
        async def session():
            yield self.db

        @asynccontextmanager
        async def checks(db):
            yield self.fake_providers_checks

        self.stuck_rung = AsyncMock()
        for active in (patch.object(stuck_actions, "worker_session", session),
                       patch.object(stuck_actions, "provider_checks", checks),
                       patch.object(sweep_worker, "worker_session", session),
                       patch.object(line_queue, "ring_stuck_actions", self.stuck_rung)):
            active.start()
            self.addCleanup(active.stop)

    async def test_each_look_books_the_next_until_it_is_settled(self):
        await self.stuck_transfer()
        await self.all_older(timedelta(minutes=3))
        self.booked.reset_mock()
        self.assertEqual(await stuck_actions.check_transfer(self.transfer_id), {"status": "waiting"})
        transfer = await self.transfer()
        self.booked.assert_awaited_once_with(self.transfer_id, at=transfer.next_check_at)

        self.booked.reset_mock()
        self.toronet.return_value = [toronet_record("0xhash", 25.0, self.started + timedelta(seconds=3))]
        self.assertEqual(await stuck_actions.check_transfer(self.transfer_id), {"status": "arrived"})
        self.booked.assert_not_awaited()

    async def test_the_sweeps_job_settles_due_transfers_late_arrivals_and_the_rest(self):
        await self.stuck_transfer()
        await self.all_older(timedelta(hours=2))
        self.toronet.return_value = [toronet_record("0xhash", 25.0, self.started + timedelta(seconds=3))]
        with patch.object(reconciliation, "auto_resolve", AsyncMock(return_value=[])) as rest:
            self.assertEqual(await stuck_actions.settle_stuck_actions(),
                             {"status": "settled", "transfer arrived": 1, "arrived late": 0})
        rest.assert_awaited_once_with(self.db, self.fake_providers_checks)
        self.assertEqual((await self.transfer()).status, WalletTransferStatus.COMPLETED)

    async def test_one_transfers_trouble_never_stops_the_others(self):
        await self.stuck_transfer()
        await self.all_older(timedelta(hours=2))
        with patch.object(transfer_confirmation, "check", AsyncMock(side_effect=RuntimeError("bug"))), \
                patch.object(reconciliation, "auto_resolve", AsyncMock(return_value=[])) as rest:
            self.assertEqual((await stuck_actions.settle_stuck_actions())["transfer error"], 1)
        rest.assert_awaited_once()

    async def test_the_sweep_rings_the_job_while_anything_is_stuck_or_watched(self):
        await sweep_worker._ring_stuck_actions()
        self.stuck_rung.assert_not_awaited()  # nothing stuck

        await self.stuck_transfer()
        await sweep_worker._ring_stuck_actions()
        self.stuck_rung.assert_awaited_once()

        await self.all_older(timedelta(hours=2))
        self.assertEqual(await self.confirm(), transfer_confirmation.NOT_SENT)
        self.assertEqual(await reconciliation.list_unknown_outcomes(self.db), [])
        self.stuck_rung.reset_mock()
        await sweep_worker._ring_stuck_actions()
        self.stuck_rung.assert_awaited_once()  # still watched for a late arrival

    async def test_the_command_has_no_auto_any_more(self):
        from tools import stuck_operations
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            stuck_operations.main(["auto"])


class AutomaticFundingTests(FundingTestCase):
    def payment_record(self, txid, amount="10"):
        # As ToroForge really shows it (test_toroforge_replies): what reaches the wallet is
        # TX_AmountToken in dollars; TX_Amount is the card charge in cents, never matched.
        return {"TX_ID": txid, "TX_Address": "0xABC", "TX_Currency": "usd", "TX_AmountToken": amount,
                "TX_Amount": str(int(float(amount) * 100) + 33)}

    async def test_the_one_unlinked_payment_is_linked_but_not_credited(self):
        item = await self.stuck_funding()
        self.db.add(PaymentTransaction(id=uuid4(), wallet_id=self.wallet.id, provider=PaymentProvider.TOROFORGE,
                                       purpose="wallet_funding", amount_minor=1000, currency="USD",
                                       status=PaymentTransactionStatus.SUCCEEDED, external_payment_id="TX-OTHER",
                                       idempotency_key="other"))
        await self.db.commit()
        self.fiat.return_value = [self.payment_record("TX-OTHER"), self.payment_record("TX-BIGGER", "11"),
                                  self.payment_record("TX-FOUND")]
        [result] = await self.auto()
        self.assertEqual(result.outcome, "resolved")
        payment = await self.db.get(PaymentTransaction, item.id)
        self.assertEqual((payment.status, payment.external_payment_id), (PaymentTransactionStatus.PENDING, "TX-FOUND"))
        await self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.cached_balance_minor, 0)
        self.assertEqual(self.fiat.await_args.kwargs["address"], "0xabc")

    async def test_no_payment_after_an_hour_closes_the_funding_start(self):
        item = await self.stuck_funding()
        await self.make_old(await self.db.get(PaymentTransaction, item.id), by=timedelta(hours=2))
        [result] = await self.auto()
        self.assertEqual(result.outcome, "resolved")
        self.assertEqual((await self.db.get(PaymentTransaction, item.id)).status, PaymentTransactionStatus.FAILED)
        # Closed by the app on its own: not by our team.
        closed = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "funding_failed"))).one()
        self.assertEqual((closed.actor_name, closed.actor_kind), ("FumiSync (automatic)", "fumisync"))

    async def test_a_payment_shown_with_our_fee_is_still_found(self):
        # ToroForge's docs do not say whether its amount includes our fee (owner, 2026-12-09): either is found.
        item = await self.stuck_funding()
        payment = await self.db.get(PaymentTransaction, item.id)
        payment.fee_minor = 3  # 0.3% of 10.00
        await self.db.commit()
        self.fiat.return_value = [self.payment_record("TX-WITH-FEE", "10.03"), self.payment_record("TX-OFF", "10.04")]
        [result] = await self.auto()
        self.assertEqual(result.outcome, "resolved")
        self.assertEqual((await self.db.get(PaymentTransaction, item.id)).external_payment_id, "TX-WITH-FEE")

    async def test_two_unlinked_payments_are_left_for_a_person(self):
        await self.stuck_funding()
        self.fiat.return_value = [self.payment_record("TX-1"), self.payment_record("TX-2")]
        [result] = await self.auto()
        self.assertEqual(result.outcome, "needs a person")


class AutomaticWalletTests(ReconciliationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.wallet = Wallet(id=uuid4(), clinic_id=uuid4(), wallet_type=WalletType.CLINIC, status=WalletStatus.ACTIVE,
                             currency="USD", cached_balance_minor=0, external_wallet_username="smile-clinic",
                             external_wallet_address="0xwallet", external_wallet_password_encrypted=encrypt_secret("old"))
        self.db.add(self.wallet)
        await self.db.commit()

    async def stuck(self, action, key, *, age=timedelta(hours=2), secrets=None):
        operation = ExternalOperation(id=uuid4(), operation_key=f"{key}:{self.wallet.id}", resource_id=self.wallet.id,
                                      action=action, request_hash="hash", state="uncertain",
                                      secrets_encrypted=encrypt_json_secret(secrets))
        self.db.add(operation)
        await self.db.commit()
        await self.make_old(operation, by=age)
        return operation.id

    async def state(self, operation_id):
        return (await self.db.get(ExternalOperation, operation_id, populate_existing=True)).state

    async def test_a_lost_key_creation_is_closed_after_an_hour_so_creation_can_restart(self):
        self.wallet.external_wallet_address = None
        await self.db.commit()
        operation_id = await self.stuck("wallet_keystore", "wallet-keystore", age=timedelta(minutes=30))
        self.assertEqual([result.outcome for result in await self.auto()], ["waiting"])
        await self.make_old(await self.db.get(ExternalOperation, operation_id), by=timedelta(hours=2))
        self.assertEqual([result.outcome for result in await self.auto()], ["resolved"])
        self.assertEqual(await self.state(operation_id), "failed")

    async def test_a_name_registered_to_this_wallet_counts_as_done(self):
        operation_id = await self.stuck("wallet_tns", "wallet-tns")
        self.tns_lookup.return_value = "0xWALLET"
        self.assertEqual([result.outcome for result in await self.auto()], ["resolved"])
        self.assertEqual(await self.state(operation_id), "succeeded")
        self.tns_lookup.assert_awaited_once_with(username="smile-clinic")

    async def test_a_name_registered_to_someone_else_needs_a_person(self):
        operation_id = await self.stuck("wallet_tns", "wallet-tns")
        self.tns_lookup.return_value = "0xsomeoneelse"
        self.assertEqual([result.outcome for result in await self.auto()], ["needs a person"])
        self.assertEqual(await self.state(operation_id), "uncertain")

    async def test_a_password_change_toronet_accepts_is_applied_to_the_wallet(self):
        operation_id = await self.stuck("wallet_password_rotation", "wallet-password", secrets={"new_password": "new"})
        self.verify_key.return_value = True
        self.assertEqual([result.outcome for result in await self.auto()], ["resolved"])
        self.verify_key.assert_awaited_once_with(address="0xwallet", password="new")
        await self.db.refresh(self.wallet)
        self.assertEqual(decode_secret(self.wallet.external_wallet_password_encrypted), "new")
        self.assertEqual(await self.state(operation_id), "applied")

    async def test_a_password_change_toronet_rejects_is_never_guessed(self):
        operation_id = await self.stuck("wallet_password_rotation", "wallet-password", secrets={"new_password": "new"})
        self.assertEqual([result.outcome for result in await self.auto()], ["needs a person"])
        await self.db.refresh(self.wallet)
        self.assertEqual(decode_secret(self.wallet.external_wallet_password_encrypted), "old")
        self.assertEqual(await self.state(operation_id), "uncertain")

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
