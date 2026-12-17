"""Rows a dental system sent that FumiSync could not read: held for our team, never dropped (owner,
2026-12-16; services.quarantine).

SQLite, the real clinic line, a fake OpenDental and a fake GoHighLevel (test_practice_to_crm). A
reader bug is a patch that refuses certain appointments while it is on, and is "fixed" (deployed)
when the patch ends: the held row is then replayed, as our team would after the fix.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import inspect, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.domain.appointment_status import BROKEN, SCHEDULED
from app.domain.errors import UnexpectedAnswer
from app.infrastructure import line_queue
from app.infrastructure.database import reload_expired
from app.integrations.practice.opendental.events import OpenDentalEvents
from app.models.entities import Audit_logs, InboundEvent, QuarantinedRow, RegisteredClinics, SyncAlert
from app.security.encryption import decode_json_secret
from app.services import installed_webhooks, quarantine
from app.services.clinic_health import as_utc
from app.services.errors import OperationFailed
from app.services.practice_webhook_service import accept_practice_changes
from clinic_rows import connections
from test_practice_to_crm import PracticeToCrmTestCase, now, od_row
from test_practice_to_crm import setUpModule, tearDownModule  # noqa: F401  (the module's guards)

GARBLED = {"AptNum": 701, "AptDateTime": "soon", "PatNum": "Jane Doe"}


def row_id(row):
    """A row's id without reading it: a rollback in the code under test expires every loaded row."""
    return inspect(row).identity[0]


def db_down(statement="COMMIT"):
    return OperationalError(statement, {}, Exception("server closed the connection unexpectedly"))


class QuarantineTestCase(PracticeToCrmTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.reader = OpenDentalEvents()
        self.clinic_id = self.clinic.id
        self.whose = quarantine.Whose(self.clinic_id)
        queued = patch.object(line_queue, "queue_clinic", AsyncMock())
        queued.start()
        self.addCleanup(queued.stop)

    async def send(self, *rows, db=None):
        """Open Dental's webhook delivering these rows as they come, read or not. The fake Open
        Dental shows each appointment row it sent."""
        for row in rows:
            if isinstance(row, dict) and "Op" in row:
                chair, shown = self.od.find(row["AptNum"])
                if shown is not None:
                    self.od.chairs[chair].remove(shown)
                self.od.chairs.setdefault(row["Op"], []).append(dict(row))
        events = self.reader.read_events(headers={"Authorization": "key", "Event-Type": "WatchTable: Appointment"},
                                         body=list(rows))
        db = db or self.db
        return await accept_practice_changes(db, await db.get(RegisteredClinics, self.clinic_id, populate_existing=True),
                                             events=events, reader=self.reader)

    async def fresh_clinic(self):
        return await self.db.get(RegisteredClinics, self.clinic_id, populate_existing=True)

    async def run_line(self, **options):
        await reload_expired(self.db, self.clinic)  # a replay's rollback expires every loaded row
        return await super().run_line(**options)

    def reader_refuses(self, *apt_nums):
        """A bug in FumiSync's reader for these appointments, until the block ends (fixed, deployed)."""
        real = OpenDentalEvents.to_change

        def refusing(reader, event):
            row = event.get("row")
            if isinstance(row, dict) and row.get("AptNum") in apt_nums:
                raise UnexpectedAnswer("OpenDental sent an appointment without a readable AptDateTime")
            return real(reader, event)
        return patch.object(OpenDentalEvents, "to_change", refusing)

    async def held(self, *states):
        query = select(QuarantinedRow).order_by(QuarantinedRow.received_at)
        if states:
            query = query.where(QuarantinedRow.state.in_(states))
        return (await self.db.scalars(query.execution_options(populate_existing=True))).all()

    async def fresh(self, row):
        return await self.db.get(QuarantinedRow, row_id(row), populate_existing=True)

    async def replay(self, row, whose=None, db=None):
        return await quarantine.replay(db or self.db, row_id(row), whose or self.whose, by="Funmi", note="reader fixed")

    async def audit(self, row=None):
        query = select(Audit_logs.action).where(Audit_logs.entity_type == quarantine.ENTITY)
        if row is not None:
            query = query.where(Audit_logs.entity_id == str(row_id(row)))
        return list((await self.db.scalars(query.order_by(Audit_logs.created_at))).all())

    async def open_alert(self, code):
        return await self.db.scalar(select(SyncAlert).where(SyncAlert.code == code, SyncAlert.resolved_at.is_(None))
                                    .execution_options(populate_existing=True))

    async def other_session(self):
        session = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)()
        self.addAsyncCleanup(session.close)
        return session

    def ghl_booking(self):
        [booking] = self.ghl.appointments.values()
        return booking


class HoldingTests(QuarantineTestCase):
    async def test_a_batch_takes_the_rows_it_can_read_and_holds_the_one_it_cannot(self):
        # Partial batch: one bad row never stops the rest, and is never dropped.
        result = await self.send(od_row(700), GARBLED, od_row(702, start="2026-12-01 11:00:00"))
        self.assertEqual((result["status"], result["received"], result["queued"], result["held"]), (200, 3, 2, 1))
        [row] = await self.held()
        self.assertEqual((row.state, row.source, row.provider, row.clinic_id, row.dso_id, row.copies, row.attempts),
                         ("held", "changes", "opendental", self.clinic_id, None, 1, 0))
        self.assertEqual(row.reason, "UnexpectedAnswer: OpenDental sent an appointment without a readable AptDateTime")
        self.assertAlmostEqual(as_utc(row.expires_at) - as_utc(row.received_at), timedelta(days=14),
                               delta=timedelta(seconds=1))
        # Encrypted: the row is a patient's appointment.
        self.assertNotIn("Jane", row.payload)
        self.assertNotIn("AptDateTime", row.payload)
        self.assertEqual(decode_json_secret(row.payload), {"table": "Appointment", "row": GARBLED})
        self.assertEqual(await self.audit(row), ["held"])

        alert = await self.open_alert(quarantine.QUARANTINED)
        self.assertEqual((alert.audience, alert.clinic_id), ("internal", self.clinic_id))  # ours, never the clinic's
        self.assertIn("1 row(s) opendental sent that FumiSync could not read are held", alert.message)
        self.assertNotIn("Jane", alert.message)
        self.assertEqual(await self.notifications(), [])  # nobody on the clinic's team is told

        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 2)  # the two it could read went through

    async def test_a_copy_sent_again_adds_to_the_row_it_copies(self):
        # Duplicate deliveries: Open Dental retrying, or the 30-minute read seeing it again. The
        # same row, byte for byte: od_row stamps DateTStamp with the clock, so two calls a second
        # apart are two different rows (review, 2026-12-16: the test failed when they straddled one).
        row = od_row(700)
        await self.send(row, GARBLED)
        result = await self.send(row, GARBLED)
        self.assertEqual((result["queued"], result["held"]), (0, 1))
        [row] = await self.held()
        self.assertEqual(row.copies, 2)
        self.assertEqual(len(await self.practice_events()), 1)
        self.assertEqual(await self.audit(row), ["held"])  # held once
        # Another change of the same appointment, still unreadable, is another row.
        await self.send({**GARBLED, "DateTStamp": "later"})
        self.assertEqual([r.copies for r in await self.held()], [2, 1])

    async def test_a_row_that_cannot_be_saved_refuses_the_delivery_so_it_comes_again(self):
        # Database failure: never answered as taken before it is held.
        real = self.db.commit
        failed = []

        async def commit_fails_once():
            if not failed:
                failed.append(True)
                raise db_down()
            return await real()
        with patch.object(self.db, "commit", commit_fails_once), self.assertRaises(OperationFailed):
            await self.send(od_row(700), GARBLED)
        self.assertEqual(await self.held(), [])
        self.assertEqual(await self.practice_events(), [])  # nothing taken: the whole batch comes again

        result = await self.send(od_row(700), GARBLED)  # Open Dental sends it again
        self.assertEqual((result["queued"], result["held"]), (1, 1))
        [row] = await self.held()
        self.assertEqual(row.copies, 1)

    async def test_a_failure_inside_the_hold_refuses_the_delivery(self):
        with patch.object(quarantine, "_hold_one", AsyncMock(side_effect=db_down("INSERT"))), \
                self.assertRaises(OperationFailed):
            await self.send(GARBLED)
        self.assertEqual(await self.held(), [])

    async def test_a_switched_off_clinic_holds_nothing_as_it_takes_nothing(self):
        clinic = await self.fresh_clinic()
        clinic.is_disabled = True
        await self.db.commit()
        result = await self.send(GARBLED)
        self.assertEqual((result["queued"], result["held"]), (0, 0))
        self.assertEqual(await self.held(), [])

    async def test_the_reason_never_holds_the_rows_values(self):
        self.assertEqual(quarantine.sanitize(TypeError("int() argument must be a string, not 'Jane Doe'")),
                         "TypeError: the row is not in the shape FumiSync reads")
        self.assertEqual(quarantine.sanitize(ValueError("time data '2026-12-01 9am' does not match")),
                         "ValueError: the row is not in the shape FumiSync reads")
        said = quarantine.sanitize(UnexpectedAnswer("OpenDental sent 'Jane Doe' born 1990-01-01 for AptNum 701"))
        self.assertNotIn("Jane", said)
        self.assertFalse(any(char.isdigit() for char in said))
        self.assertEqual(quarantine.shape({"AptNum": 701, "PatNum": "Jane Doe", "Rows": [{"x": None}, {"x": 1}]}),
                         {"AptNum": "int", "PatNum": "str", "Rows": [{"x": "null"}, "… 2 items"]})

    async def test_the_time_a_row_is_kept_is_a_setting(self):
        with patch.object(quarantine.settings, "quarantine_keep_days", 3):
            await self.send(GARBLED)
            self.assertEqual(quarantine.escalate_before(), timedelta(days=1, hours=12))
        [row] = await self.held()
        self.assertAlmostEqual(as_utc(row.expires_at) - as_utc(row.received_at), timedelta(days=3),
                               delta=timedelta(seconds=1))


class ReplayTests(QuarantineTestCase):
    async def test_a_fixed_reader_replays_the_row_through_the_line_and_nothing_of_it_is_kept(self):
        with self.reader_refuses(700):
            await self.send(od_row(700))
        [row] = await self.held()

        self.assertEqual(await self.replay(row), "replaying")
        row = await self.fresh(row)
        [event] = await self.practice_events()
        self.assertEqual((row.state, row.event_ids, row.attempts), ("replaying", [str(event.id)], 1))
        # Dated when it first arrived, and replayed: the line reads the appointment again first.
        self.assertEqual(as_utc(event.received_at), as_utc(row.received_at))
        self.assertIsNotNone(event.replayed_at)
        self.assertEqual(await self.replay(row), "not held")  # already being replayed

        self.assertEqual(await quarantine.sweep(self.db), {"recovered": 0, "superseded": 0, "escalated": 0,
                                                           "expired": 0})  # not through the line yet
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        self.assertEqual((await quarantine.sweep(self.db))["recovered"], 1)
        row = await self.fresh(row)
        self.assertEqual((row.state, row.payload), ("recovered", None))
        self.assertIsNotNone(row.settled_at)
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINED))  # nothing held: the alert closes
        self.assertEqual(await self.audit(row), ["held", "replayed", "recovered"])

    async def test_a_newer_change_synced_since_wins_over_the_replayed_one(self):
        # Out of order: the held change is older than one that went through meanwhile.
        with self.reader_refuses(700):
            await self.send(od_row(700, start="2026-12-01 09:00:00"))
        [row] = await self.held()
        row.received_at = now() - timedelta(minutes=1)  # SQLite keeps whole seconds: a minute earlier
        await self.db.commit()
        await self.send(od_row(700, start="2026-12-01 11:00:00"))
        await self.run_line()
        self.assertEqual(self.ghl_booking()["startTime"], "2026-12-01T11:00:00+00:00")

        [row] = await self.held()
        self.assertEqual(await self.replay(row), "replaying")
        await self.run_line()
        self.assertEqual(self.ghl_booking()["startTime"], "2026-12-01T11:00:00+00:00")
        self.assertEqual(self.ghl.updates, [])
        replayed = [event for event in await self.practice_events() if event.replayed_at is not None]
        self.assertEqual([event.processing_status for event in replayed], ["superseded"])
        self.assertEqual((await quarantine.sweep(self.db))["recovered"], 1)

    async def test_a_held_move_is_not_put_back_over_a_later_cancellation(self):
        await self.booked(od_row(700))
        with self.reader_refuses(700):
            await self.send(od_row(700, start="2026-12-01 10:00:00"))
        await self.send(od_row(700, start="2026-12-01 10:00:00", status="Broken"))
        await self.run_line()
        self.assertEqual((await self.appointment()).status, BROKEN)

        [row] = await self.held()
        await self.replay(row)
        await self.run_line()
        self.assertEqual((await self.appointment()).status, BROKEN)
        self.assertEqual(self.ghl_booking()["appointmentStatus"], "cancelled")

    async def test_the_replay_goes_by_what_the_dental_system_shows_now_not_by_the_held_row(self):
        # The held row says booked at 10:00; the appointment was deleted since, and that deletion
        # never came (the clinic was switched off then). The replay cancels it: never brings it back.
        await self.booked(od_row(700))
        with self.reader_refuses(700):
            await self.send(od_row(700, start="2026-12-01 10:00:00"))
        chair, shown = self.od.find(700)
        self.od.chairs[chair].remove(shown)

        [row] = await self.held()
        await self.replay(row)
        await self.run_line()
        booking = self.ghl_booking()
        self.assertEqual((booking["appointmentStatus"], booking["startTime"]),
                         ("cancelled", "2026-12-01T09:00:00+00:00"))
        self.assertEqual(len(self.ghl.creates), 1)

    async def test_held_rows_of_one_appointment_book_it_once(self):
        # No duplicate bookings: two held changes of a new appointment, replayed, then a copy read.
        with self.reader_refuses(700):
            await self.send(od_row(700))
            await self.send(od_row(700, start="2026-12-01 09:30:00"))
        first, second = await self.held()
        self.assertEqual(await self.replay(first), "replaying")
        self.assertEqual(await self.replay(second), "replaying")
        await self.run_line()
        await self.send(od_row(700, start="2026-12-01 09:30:00"))  # Open Dental's next copy, readable
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 1)
        self.assertEqual(self.ghl_booking()["startTime"], "2026-12-01T09:30:00+00:00")
        self.assertEqual((await quarantine.sweep(self.db))["recovered"], 2)

    async def test_two_replays_at_once_take_the_row_once(self):
        # Concurrent replay: two of our team, or two terminals, on the same row.
        with self.reader_refuses(700, 701):
            await self.send(od_row(700), od_row(701, start="2026-12-01 11:00:00"))
        first, second = await self.held()
        other = await self.other_session()
        real = quarantine._through_the_intake
        seen = []

        async def meanwhile(db, held, context):
            seen.append(await self.replay(held, db=other))  # the other one, while the first is under way
            return await real(db, held, context)
        with patch.object(quarantine, "_through_the_intake", meanwhile):
            self.assertEqual(await self.replay(first), "replaying")
        self.assertEqual(seen, ["not held"])

        # And both started at the same moment.
        outcomes = await asyncio.gather(self.replay(second), self.replay(second, db=await self.other_session()))
        self.assertEqual(sorted(outcomes), ["not held", "replaying"])
        self.assertEqual(len(await self.practice_events()), 2)  # one change each
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 2)
        self.assertEqual([(await self.fresh(row)).attempts for row in (first, second)], [1, 1])

    async def test_a_replay_the_database_fails_leaves_the_row_held_to_replay_again(self):
        with self.reader_refuses(700):
            await self.send(od_row(700))
        [row] = await self.held()
        with patch("app.services.practice_webhook_service.accept_practice_changes",
                   AsyncMock(side_effect=db_down("INSERT"))):
            self.assertEqual(await self.replay(row), "failed")
        row = await self.fresh(row)
        self.assertEqual((row.state, row.attempts, row.event_ids), ("held", 1, None))
        self.assertIsNotNone(row.payload)
        self.assertEqual(await self.practice_events(), [])
        self.assertEqual(await self.replay(row), "replaying")
        self.assertEqual(await self.audit(row), ["held", "replay_failed", "replayed"])

    async def test_a_row_still_unreadable_stays_held(self):
        await self.send(GARBLED)
        [row] = await self.held()
        self.assertEqual(await self.replay(row), "still unreadable")
        row = await self.fresh(row)
        self.assertEqual((row.state, row.attempts), ("held", 1))
        self.assertEqual(await self.practice_events(), [])
        self.assertEqual(await self.audit(row), ["held", "replay_still_unreadable"])

    async def test_a_switched_off_clinic_keeps_its_rows_held(self):
        with self.reader_refuses(700):
            await self.send(od_row(700))
        clinic = await self.fresh_clinic()
        clinic.is_disabled = True
        await self.db.commit()
        [row] = await self.held()
        self.assertEqual(await self.replay(row), "not now: the clinic is switched off")
        self.assertEqual((await self.fresh(row)).state, "held")

    async def test_nothing_for_the_line_to_do_settles_it_at_once(self):
        await self.booked(od_row(700))
        with self.reader_refuses(700):
            await self.send(od_row(700))  # the same as GoHighLevel shows already
        [row] = await self.held()
        self.assertEqual(await self.replay(row), "recovered")
        self.assertEqual(((row := await self.fresh(row)).state, row.payload), ("recovered", None))

    async def test_our_team_reaches_a_row_only_by_naming_whose_it_is(self):
        # Tenant isolation.
        other = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name="Harbour", clinic_number=2,
                                  clinic_timezone="UTC", integrations=connections(), owner_id=self.owner.id)
        self.db.add(other)
        await self.db.commit()
        with self.reader_refuses(700):
            await self.send(od_row(700))
        [row] = await self.held()
        theirs = quarantine.Whose(other.id)
        self.assertEqual(await quarantine.list_rows(self.db, theirs), [])
        self.assertIsNone(await quarantine.show(self.db, row_id(row), theirs, by="Funmi"))
        self.assertEqual(await self.replay(row, whose=theirs), "not held")
        self.assertEqual(await self.replay(row, whose=quarantine.Whose()), "not held")
        self.assertFalse(await quarantine.drop(self.db, row_id(row), theirs, by="Funmi", note="mine"))
        self.assertEqual(((row := await self.fresh(row)).state, row.attempts), ("held", 0))
        self.assertEqual([r.id for r in await quarantine.list_rows(self.db, self.whose)], [row_id(row)])

    async def test_show_gives_the_shape_never_the_values_and_is_recorded(self):
        await self.send(GARBLED)
        [row] = await self.held()
        with self.assertRaises(ValueError):
            await quarantine.show(self.db, row_id(row), self.whose, by=" ")
        shown = await quarantine.show(self.db, row_id(row), self.whose, by="Funmi")
        self.assertEqual(shown["shape"], {"table": "str", "row": {"AptNum": "int", "AptDateTime": "str",
                                                                  "PatNum": "str"}})
        self.assertNotIn("Jane", repr(shown))
        self.assertEqual(await self.audit(row), ["held", "viewed"])

    async def test_a_row_dropped_by_our_team_keeps_nothing(self):
        await self.send(GARBLED)
        [row] = await self.held()
        with self.assertRaises(ValueError):
            await quarantine.drop(self.db, row_id(row), self.whose, by="Funmi", note="")
        self.assertTrue(await quarantine.drop(self.db, row_id(row), self.whose, by="Funmi", note="a test row from IT"))
        row = await self.fresh(row)
        self.assertEqual((row.state, row.payload), ("dropped", None))
        self.assertEqual(await self.replay(row), "not held")
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINED))


class SweepTests(QuarantineTestCase):
    async def test_our_team_is_told_before_a_row_is_removed_then_it_is_removed_unread(self):
        # Expired records.
        await self.send(GARBLED)
        [row] = await self.held()
        row.expires_at = now() + timedelta(days=2)
        await self.db.commit()
        self.assertEqual((await quarantine.sweep(self.db))["escalated"], 1)
        alert = await self.open_alert(quarantine.QUARANTINE_EXPIRING)
        self.assertEqual(alert.audience, "internal")
        self.assertIn("are removed unread from", alert.message)
        self.assertEqual((await quarantine.sweep(self.db))["escalated"], 0)  # told once

        row = await self.fresh(row)
        row.expires_at = now() - timedelta(seconds=1)
        await self.db.commit()
        self.assertEqual((await quarantine.sweep(self.db))["expired"], 1)
        row = await self.fresh(row)
        self.assertEqual((row.state, row.payload), ("expired", None))
        self.assertEqual(await self.replay(row), "not held")
        self.assertIn("were removed unread after 14 days", (await self.open_alert(quarantine.QUARANTINE_EXPIRED)).message)
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINED))
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINE_EXPIRING))
        self.assertEqual(await self.audit(row), ["held", "escalated", "expired"])

        self.assertTrue(await quarantine.acknowledge_expired(self.db, self.whose, by="Funmi", note="told the clinic"))
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINE_EXPIRED))

    async def test_a_row_being_replayed_is_removed_too_once_kept_too_long(self):
        with self.reader_refuses(700):
            await self.send(od_row(700))
        [row] = await self.held()
        await self.replay(row)
        [event] = await self.practice_events()
        event.processing_status = "dead"  # the line could not get it through
        row = await self.fresh(row)
        row.expires_at = now() - timedelta(seconds=1)
        await self.db.commit()
        self.assertEqual(await quarantine.sweep(self.db), {"recovered": 0, "superseded": 0, "escalated": 0,
                                                           "expired": 1})
        self.assertEqual(((row := await self.fresh(row)).state, row.payload), ("expired", None))
        # Its change is in the line (the dead queue alerts our team of it): not "removed unread".
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINE_EXPIRED))

    async def test_a_replay_whose_change_is_dead_waits_until_it_goes_through(self):
        with self.reader_refuses(700):
            await self.send(od_row(700))
        [row] = await self.held()
        await self.replay(row)
        [event] = await self.practice_events()
        event.processing_status = "dead"
        await self.db.commit()
        await quarantine.sweep(self.db)
        self.assertEqual((await self.fresh(row)).state, "replaying")  # never said to have gone through
        event.processing_status = "processed"  # resent from the dead queue (tools.sync_line replay)
        await self.db.commit()
        await quarantine.sweep(self.db)
        self.assertEqual((await self.fresh(row)).state, "recovered")

    async def test_a_replay_that_died_on_the_way_is_held_again(self):
        await self.send(GARBLED)
        [row] = await self.held()
        row.state, row.replayed_at = "replaying", now() - timedelta(minutes=20)
        await self.db.commit()
        await quarantine.sweep(self.db)
        self.assertEqual((await self.fresh(row)).state, "held")
        self.assertEqual(await self.audit(row), ["held", "replay_abandoned"])

        row = await self.fresh(row)
        row.state, row.replayed_at = "replaying", now() - timedelta(minutes=1)  # still under way
        await self.db.commit()
        await quarantine.sweep(self.db)
        self.assertEqual((await self.fresh(row)).state, "replaying")


class ExpiryReviewTests(QuarantineTestCase):
    """Review, 2026-12-16: a replay stopped between its claim and the line was removed as handed
    over, unannounced; a mark saved before its alert lost the alert for good; and a row past its time
    could still be replayed."""

    async def stopped_replay(self, *, claimed_minutes_ago, event_ids=None):
        """A row claimed for a replay that stopped (a deploy, a crash) before its change reached the
        line, now past the time it is kept."""
        await self.send(GARBLED)
        [row] = await self.held()
        row.state, row.replayed_at, row.event_ids = "replaying", now() - timedelta(minutes=claimed_minutes_ago), event_ids
        row.expires_at = now() - timedelta(seconds=1)
        await self.db.commit()
        return row

    async def test_a_replay_stopped_before_the_line_is_removed_unread_and_our_team_told(self):
        row = await self.stopped_replay(claimed_minutes_ago=1)
        self.assertEqual((await quarantine.sweep(self.db))["expired"], 0)  # it may still be on its way
        self.assertEqual((await self.fresh(row)).state, "replaying")
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINE_EXPIRED))

        row = await self.fresh(row)
        row.replayed_at = now() - timedelta(minutes=20)  # it stopped: nothing came of it
        await self.db.commit()
        self.assertEqual((await quarantine.sweep(self.db))["expired"], 1)
        self.assertEqual(((row := await self.fresh(row)).state, row.payload), ("expired", None))
        self.assertIn("were removed unread", (await self.open_alert(quarantine.QUARANTINE_EXPIRED)).message)

    async def test_a_replay_is_handed_over_only_when_its_changes_are_found_saved(self):
        for event_ids in (None, [str(uuid4())]):  # nothing noted, or a change the line no longer has
            with self.subTest(event_ids=event_ids):
                for alert in (await self.db.scalars(select(SyncAlert))).all():
                    await self.db.delete(alert)
                for old in await self.held():
                    await self.db.delete(old)
                await self.db.commit()
                row = await self.stopped_replay(claimed_minutes_ago=20, event_ids=event_ids)
                self.assertEqual(await quarantine._expire(self.db), 1)  # on its own, whatever ran before it
                self.assertEqual((await self.fresh(row)).state, "expired")
                self.assertIsNotNone(await self.open_alert(quarantine.QUARANTINE_EXPIRED))
                [expired] = [line for line in await self.audit_details(row) if line["action"] == "expired"]
                self.assertTrue(expired["details"]["unread"])

    async def audit_details(self, row):
        return [{"action": action, "details": decode_json_secret(details["encrypted"])} for action, details in (await self.db.execute(
            select(Audit_logs.action, Audit_logs.details).where(Audit_logs.entity_id == str(row_id(row))))).all()]

    async def test_a_row_past_its_time_is_never_replayed(self):
        with self.reader_refuses(700):
            await self.send(od_row(700))
        [row] = await self.held()
        row.expires_at = now() - timedelta(seconds=1)  # the sweep has not removed it yet
        await self.db.commit()
        self.assertEqual(await self.replay(row), "expired")
        row = await self.fresh(row)
        self.assertEqual((row.state, row.attempts), ("held", 0))  # never claimed
        self.assertEqual(await self.practice_events(), [])  # nothing reached the line
        self.assertEqual((await quarantine.sweep(self.db))["expired"], 1)  # the sweep removes it, and tells
        self.assertIsNotNone(await self.open_alert(quarantine.QUARANTINE_EXPIRED))

    async def test_an_escalation_whose_alert_fails_is_told_on_the_next_sweep(self):
        await self.send(GARBLED)
        [row] = await self.held()
        row.expires_at = now() + timedelta(days=2)
        await self.db.commit()
        with patch.object(quarantine.sync_alerts, "note_internal", AsyncMock(side_effect=db_down("INSERT"))), \
                self.assertLogs("app.services.quarantine", "ERROR"):
            self.assertEqual((await quarantine.sweep(self.db))["escalated"], 0)
        self.assertIsNone((await self.fresh(row)).escalated_at)  # not marked, as not told
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINE_EXPIRING))
        self.assertEqual((await quarantine.sweep(self.db))["escalated"], 1)
        self.assertIsNotNone((await self.fresh(row)).escalated_at)
        self.assertIsNotNone(await self.open_alert(quarantine.QUARANTINE_EXPIRING))

    async def test_an_expiry_whose_alert_fails_removes_nothing_until_told(self):
        await self.send(GARBLED)
        [row] = await self.held()
        row.expires_at = now() - timedelta(seconds=1)
        await self.db.commit()
        real = quarantine.sync_alerts.note_internal

        async def fails_for_the_expired_alert(db, clinic, **alert):
            if alert["code"] == quarantine.QUARANTINE_EXPIRED:
                raise db_down("INSERT")
            return await real(db, clinic, **alert)

        with patch.object(quarantine.sync_alerts, "note_internal", fails_for_the_expired_alert), \
                self.assertLogs("app.services.quarantine", "ERROR"):
            self.assertEqual((await quarantine.sweep(self.db))["expired"], 0)
        row = await self.fresh(row)
        self.assertEqual(row.state, "held")
        self.assertIsNotNone(row.payload)  # kept until our team can be told
        self.assertEqual((await quarantine.sweep(self.db))["expired"], 1)
        self.assertIsNotNone(await self.open_alert(quarantine.QUARANTINE_EXPIRED))

    async def test_rows_held_with_no_alert_open_are_told_again(self):
        with patch.object(quarantine.sync_alerts, "raise_alert", AsyncMock(side_effect=db_down("INSERT"))), \
                self.assertLogs("app.services.quarantine", "ERROR"):
            await self.send(GARBLED)  # held, but the alert failed
        self.assertEqual(len(await self.held()), 1)
        self.assertIsNone(await self.open_alert(quarantine.QUARANTINED))
        await quarantine.sweep(self.db)
        self.assertIn("could not read are held for our team", (await self.open_alert(quarantine.QUARANTINED)).message)

    async def test_nobodys_rows_about_to_go_are_logged_for_our_team(self):
        await installed_webhooks.route(self.db, b"{not json")
        [row] = await self.held()
        row.expires_at = now() + timedelta(days=2)
        await self.db.commit()
        with self.assertLogs("app.services.quarantine", "ERROR") as logged:
            self.assertEqual((await quarantine.sweep(self.db))["escalated"], 1)
        self.assertTrue(any("removed unread from" in line for line in logged.output))


class NexHealthMessageTests(QuarantineTestCase):
    async def test_a_signed_message_that_cannot_be_read_is_held_as_nobodys(self):
        self.assertEqual(await installed_webhooks.route(self.db, b"{not json"), "held")
        self.assertEqual(await installed_webhooks.route(self.db, b"{not json"), "held")
        [row] = await self.held()
        self.assertEqual((row.clinic_id, row.dso_id, row.source, row.provider, row.copies),
                         (None, None, "message", "nexhealth", 2))
        self.assertEqual(quarantine.message_body(decode_json_secret(row.payload)), b"{not json")
        self.assertEqual(await self.replay(row), "not held")  # not the clinic's
        nobodys = quarantine.Whose()
        self.assertEqual(await self.replay(row, whose=nobodys), "still unreadable")
        shown = await quarantine.show(self.db, row_id(row), nobodys, by="Funmi")
        self.assertEqual(shown["shape"], "not JSON (9 bytes)")

    async def test_a_message_about_an_appointment_without_it_is_held(self):
        body = b'{"subdomain": "green-river", "event_name": "appointment_updated", "data": {}}'
        self.assertEqual(await installed_webhooks.route(self.db, body), "held")
        other = b'{"subdomain": "green-river", "event_name": "patient_created", "data": {}}'
        self.assertEqual(await installed_webhooks.route(self.db, other), "ignored")  # an event FumiSync does not read
        self.assertEqual(len(await self.held()), 1)


class ScopeTests(QuarantineTestCase):
    def test_a_row_is_a_clinics_or_a_dsos_never_both(self):
        with self.assertRaises(ValueError):
            quarantine.Whose(uuid4(), uuid4())
        self.assertEqual(quarantine.Whose(dso_id=self.clinic.id).subject, f"dso:{self.clinic.id}")
        self.assertEqual(quarantine.Whose().tool_scope, "--unattributed")


class ToolTests(QuarantineTestCase):
    """tools.quarantine: our team's commands, each naming whose rows it is about."""

    async def tool(self, *argv):
        import contextlib
        import io
        from tools import quarantine as tool
        args = tool.checked(list(argv))
        if args is None:
            return None
        output = io.StringIO()
        session = MagicMock(__aenter__=AsyncMock(return_value=self.db), __aexit__=AsyncMock(return_value=False))
        with patch.object(tool, "AsyncSessionLocal", return_value=session), contextlib.redirect_stdout(output):
            code = await tool.run(args)
        return code, output.getvalue()

    async def test_every_command_names_whose_rows_it_is_about(self):
        import contextlib
        import io
        from tools import quarantine as tool
        for argv in (["list"], ["replay", "--all", "--by", "Funmi"], ["list", "--clinic", str(self.clinic_id), "--dso",
                                                                       str(uuid4())]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                tool.checked(argv)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            tool.checked(["replay", "--clinic", str(self.clinic_id), "--by", "Funmi"])  # an id, or --all

    async def test_list_then_replay_all_once_the_reader_is_fixed(self):
        with self.reader_refuses(700, 701):
            await self.send(od_row(700), od_row(701, start="2026-12-01 11:00:00"), GARBLED)
        code, listed = await self.tool("list", "--clinic", str(self.clinic_id))
        self.assertEqual(code, 0)
        self.assertIn("3 row(s)", listed)
        self.assertNotIn("Jane", listed)
        self.assertEqual(await self.tool("list", "--unattributed"), (0, "Nothing held.\n"))

        code, replayed = await self.tool("replay", "--all", "--clinic", str(self.clinic_id), "--by", "Funmi",
                                         "--note", "reader fixed")
        self.assertEqual(code, 1)  # one of them is still unreadable
        self.assertEqual(sorted(line.split(": ", 1)[1] for line in replayed.strip().splitlines()),
                         ["replaying", "replaying", "still unreadable"])
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 2)

    async def test_drop_asks_first(self):
        await self.send(GARBLED)
        [row] = await self.held()
        with patch("builtins.input", return_value="no"), patch("sys.stdout"):
            self.assertIsNone(await self.tool("drop", str(row_id(row)), "--clinic", str(self.clinic_id), "--by", "Funmi",
                                              "--note", "noise"))
        self.assertEqual((await self.fresh(row)).state, "held")
        code, said = await self.tool("drop", str(row_id(row)), "--clinic", str(self.clinic_id), "--by", "Funmi",
                                     "--note", "noise", "--yes")
        self.assertEqual((code, said), (0, "Dropped; nothing of it is kept.\n"))
        self.assertEqual(await self.audit(row), ["held", "dropped"])
