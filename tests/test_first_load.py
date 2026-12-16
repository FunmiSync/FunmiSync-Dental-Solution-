"""A new clinic's start (owner, 2026-12-09): the keys are tested first, and only when both systems
say yes are the dental system's appointments of the coming 60 days copied to the CRM.

- Both keys pass: the appointments dated from today to 60 days on join the clinic's line, quietly
  (no CRM automations), after its live changes, not billed. Once they have gone through, the
  dental system is told to send its changes, owed from the moment they were read.
- A key is not correct: nothing is copied, and the clinic's team is told which key, by email and in
  the bell. New keys start it again.
- A system does not answer: tested again every 10 minutes; after an hour the team is told.
- A booking the CRM already has for the patient at that time is linked, not made again.

SQLite, the real clinic line, the fake OpenDental and GoHighLevel of the practice-to-CRM tests.
"""
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, patch

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select

from app.domain.appointment_status import SCHEDULED
from app.domain.errors import IncompleteAnswer
from app.infrastructure import line_queue, pacer
from app.infrastructure.workers import appointments as worker
from app.integrations.crm.ghl.client import GhlAuthError, GhlNotFoundError, GhlUnavailableError
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.client import (
    OpenDentalAuthError, OpenDentalRequestError, OpenDentalUnavailableError,
)
from app.models.entities import AppointmentSyncLog, ClinicFirstLoad, QuarantinedRow, RoleType
from app.services import clinic_line as line, first_load, practice_changes, quarantine
from app.services.clinic_health import as_utc
from app.services.appointment_service import PRACTICE_CREDENTIALS
from app.services.contact_creation import CONTACT_NO_PHONE
from app.services.crm_appointment_service import CRM_CREDENTIALS, CRM_DUPLICATES
from test_practice_to_crm import (  # noqa: F401  (the module's guards)
    FakeOpenDentalPatients, PracticeToCrmTestCase, od_row, setUpModule, tearDownModule,
)


def now():
    return datetime.now(timezone.utc)


def day(offset: int) -> str:
    """A day of the clinic's calendar (the test clinic is on UTC), as OpenDental writes it."""
    return (now().date() + timedelta(days=offset)).isoformat()


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class FakeOpenDentalSchedule(FakeOpenDentalPatients):
    """The fake OpenDental, with its chairs list (the key test) and its appointments by date."""

    def __init__(self):
        super().__init__()
        self.asked_between = []
        self.chair_reads = 0
        self.read_fails = False  # the key test is answered; the read of the appointments is not
        self.read_refused = False  # the keys pass the test, then are refused (changed in OpenDental meanwhile)
        self.read_priorities = []  # the pace's priority at each read
        self.patient_priorities = []

    async def get_patient(self, PatNum):
        self.patient_priorities.append(pacer.priority())
        return await super().get_patient(PatNum)

    async def list_operatories(self):
        self._answer()
        self.chair_reads += 1
        return [{"OperatoryNum": 1}, {"OperatoryNum": 2}]

    async def get_appointments_between(self, dateStart, dateEnd, *, offset=0):
        self._answer()
        self.read_priorities.append(pacer.priority())
        if self.read_refused:
            raise OpenDentalAuthError("OpenDental rejected clinic credentials")
        if self.read_fails:
            raise OpenDentalUnavailableError("OpenDental connection failed")
        self.asked_between.append((dateStart, dateEnd, offset))
        rows = sorted((row for rows in self.chairs.values() for row in rows
                       if dateStart <= row["AptDateTime"][:10] <= dateEnd), key=lambda row: row["AptNum"])
        return [dict(row) for row in rows[offset:offset + 100]]


class FirstLoadTestCase(PracticeToCrmTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.od = FakeOpenDentalSchedule()
        self.manager = await self.user("manager", RoleType.MANAGER)
        # Registered a moment ago: its first load has not started.
        self.clinic.connection("practice").first_load_done_at = None
        first_load.start(self.db, self.clinic)
        await self.db.commit()
        self.ring = AsyncMock()
        for active in (patch.object(first_load, "practice_system_for", lambda clinic: OpenDentalPractice(self.od)),
                       patch.object(line_queue, "ring_first_load", self.ring)):
            active.start()
            self.addCleanup(active.stop)

    def book(self, apt_num, days, *, patient=101, chair=1, status="Scheduled", time="09:00:00"):
        """The front desk's appointment in OpenDental, days from today."""
        row = od_row(apt_num, patient=patient, chair=chair, start=f"{day(days)} {time}", status=status)
        self.od.chairs.setdefault(chair, []).append(row)
        return row

    async def start(self):
        """The worker's first-load job, then the email job it rang."""
        result = await first_load.run(self.db, self.clinic.id)
        await worker.send_alert_emails()
        return result

    async def load(self):
        return await self.db.scalar(select(ClinicFirstLoad).where(ClinicFirstLoad.clinic_id == self.clinic.id)
                                    .execution_options(populate_existing=True))

    async def first_load_events(self):
        return [event for event in await self.practice_events() if event.first_load]

    async def open_alerts(self):
        return {alert.code: alert for alert in await self.alerts() if alert.resolved_at is None}

    async def due(self):
        """Let the 10 minutes pass."""
        load = await self.load()
        load.test_at = now() - timedelta(seconds=1)
        await self.db.commit()


class BothKeysPassTests(FirstLoadTestCase):
    async def test_the_coming_60_days_are_read_once_both_keys_answer_yes(self):
        self.book(701, 0)
        self.book(702, 60)
        self.book(703, -1)   # yesterday: not part of it
        self.book(704, 61)   # past the 60 days

        self.assertEqual(await self.start(), "loading")

        self.assertEqual(self.od.chair_reads, 1)            # the dental system's test
        self.crm_timezone.assert_awaited()                  # the CRM's test
        self.assertEqual(self.od.asked_between, [(day(0), day(60), 0)])
        load = await self.load()
        self.assertEqual((load.stage, load.appointments, load.queued, load.problem), ("loading", 2, 2, None))
        events = await self.first_load_events()
        self.assertEqual(sorted(event.event_id for event in events), ["practice:701", "practice:702"])
        # Each dated when it was read: a live change made after it is newer.
        self.assertEqual({utc(event.received_at) for event in events}, {utc(load.read_at)})
        self.wake.assert_awaited()

    async def test_they_go_to_the_crm_quietly_and_unbilled_then_the_system_sends_its_changes(self):
        self.book(701, 1)
        await self.start()
        self.assertEqual(await self.start(), "loading")  # still waiting its turn: not done
        self.assertIsNone(self.clinic.connection("practice").first_load_done_at)

        await self.run_line()

        [booking] = self.ghl.creates
        self.assertFalse(booking.toNotify)  # the first load runs no CRM automations
        [event] = await self.first_load_events()
        self.assertEqual(event.processing_status, "processed")
        log = await self.db.get(AppointmentSyncLog, event.sync_log_id, populate_existing=True)
        self.assertFalse(log.is_billable)
        read_at = (await self.load()).read_at

        self.assertEqual(await self.start(), "done")

        practice = (await self.fresh_clinic()).connection("practice")
        self.assertIsNotNone(practice.first_load_done_at)
        self.assertEqual(utc(practice.changes_owed_from), utc(read_at))  # owed from the read, not the end
        self.assertEqual((await self.load()).stage, "done")
        self.assertEqual(await self.start(), "nothing to do")

    async def test_nothing_to_copy_is_done_at_once(self):
        self.assertEqual(await self.start(), "done")
        self.assertIsNotNone((await self.fresh_clinic()).connection("practice").first_load_done_at)

    async def test_what_is_not_a_visit_or_not_in_the_chair_map_does_not_join(self):
        self.book(701, 1)
        self.book(702, 1, status="Planned")
        self.book(703, 1, chair=9)  # a chair the clinic does not sync
        self.od.chairs[1].append({"AptNum": 704, "Op": 1, "AptDateTime": f"{day(1)} 10:00:00"})  # unreadable

        await self.start()

        self.assertEqual([event.event_id for event in await self.first_load_events()], ["practice:701"])
        load = await self.load()
        self.assertEqual((load.appointments, load.queued), (3, 1))

    async def test_one_the_crm_already_shows_as_the_dental_system_does_does_not_join(self):
        # FumiSync copied it already (a clinic registered before, starting again with new keys).
        practice = self.clinic.connection("practice")
        practice.first_load_done_at = now()
        await self.db.commit()
        await self.booked(od_row(701, start=f"{day(2)} 09:00:00"))  # OpenDental now shows it so too
        practice = (await self.fresh_clinic()).connection("practice")
        practice.first_load_done_at = None
        await self.db.commit()
        self.book(702, 2, time="10:00:00")

        await self.start()

        self.assertEqual([event.event_id for event in await self.first_load_events()], ["practice:702"])
        self.assertEqual((await self.load()).appointments, 2)

    async def test_another_clinics_appointment_is_left_out(self):
        self.book(701, 1)
        self.od.chairs[1].append(od_row(702, start=f"{day(1)} 10:00:00", clinic=2))  # one database, two clinics

        await self.start()

        self.assertEqual([event.event_id for event in await self.first_load_events()], ["practice:701"])

    async def test_its_calls_to_the_dental_system_wait_for_turns_no_live_change_wants(self):
        self.book(701, 1)
        await self.start()
        await self.run_line()

        self.assertEqual(self.od.read_priorities, [pacer.BULK])
        self.assertEqual(set(self.od.patient_priorities), {pacer.BULK})

    async def test_live_changes_go_before_the_first_load(self):
        self.book(701, 1)
        await self.start()
        # A CRM booking that came after the appointments were read: newer, and still first.
        john = await self.event("John", "Ade", "09:00", received_at=now() + timedelta(minutes=1))

        nxt = await line.ready_event(self.db, await self.fresh_clinic(), now())
        self.assertEqual(nxt.id, john.id)


class KeysWrongTests(FirstLoadTestCase):
    async def test_a_wrong_dental_key_is_named_by_email_and_in_the_bell_and_nothing_is_copied(self):
        self.book(701, 1)
        self.od.keys_rejected = True
        team = sorted([self.owner.id, self.manager.id])

        self.assertEqual(await self.start(), "keys wrong")

        self.assertEqual(self.od.asked_between, [])
        self.assertEqual(await self.first_load_events(), [])
        load = await self.load()
        self.assertEqual((load.stage, load.test_at), ("keys_wrong", None))
        alert = (await self.open_alerts())[PRACTICE_CREDENTIALS]
        for words in ("OpenDental keys are not correct", "developer key", "customer key", "settings page"):
            self.assertIn(words, alert.message)
        self.assertNotIn(CRM_CREDENTIALS, await self.open_alerts())  # GoHighLevel said yes
        self.email.assert_awaited_once()
        self.assertEqual(self.email.await_args.kwargs["to"], "manager@clinic.example")
        self.assertEqual(sorted(n.user_id for n in await self.notifications()), team)

        self.assertEqual(await self.start(), "nothing to do")  # waits for new keys, untested
        self.assertEqual(self.od.chair_reads, 0)

    async def test_a_wrong_crm_key_is_named(self):
        self.crm_timezone.side_effect = GhlAuthError("GoHighLevel rejected clinic credentials")

        self.assertEqual(await self.start(), "keys wrong")

        alerts = await self.open_alerts()
        self.assertIn("GoHighLevel API key is not correct for location location", alerts[CRM_CREDENTIALS].message)
        self.assertNotIn(PRACTICE_CREDENTIALS, alerts)

    async def test_a_wrong_location_is_named(self):
        self.crm_timezone.side_effect = GhlNotFoundError("GoHighLevel has no such record")

        await self.start()

        self.assertIn("location id location is not correct", (await self.open_alerts())[CRM_CREDENTIALS].message)

    async def test_both_wrong_both_are_named(self):
        self.od.keys_rejected = True
        self.crm_timezone.side_effect = GhlAuthError("GoHighLevel rejected clinic credentials")

        await self.start()

        self.assertEqual(set(await self.open_alerts()), {PRACTICE_CREDENTIALS, CRM_CREDENTIALS})
        load = await self.load()
        self.assertIn("OpenDental keys are not correct", load.problem)
        self.assertIn("GoHighLevel API key is not correct", load.problem)

    async def test_a_dental_system_refusing_the_test_names_the_clinic_number_too(self):
        async def refused():
            raise OpenDentalRequestError("OpenDental refused the request: ClinicNum not found")

        with patch.object(self.od, "list_operatories", refused):
            self.assertEqual(await self.start(), "keys wrong")

        message = (await self.open_alerts())[PRACTICE_CREDENTIALS].message
        self.assertIn("clinic number 1", message)
        self.assertIn("customer key", message)

    async def test_keys_refused_by_the_read_after_passing_the_test_are_named(self):
        self.book(701, 1)
        self.od.read_refused = True

        self.assertEqual(await self.start(), "keys wrong")

        load = await self.load()
        self.assertEqual((load.stage, load.read_at), ("keys_wrong", None))
        self.assertIn("OpenDental keys are not correct", (await self.open_alerts())[PRACTICE_CREDENTIALS].message)
        self.assertEqual(await self.first_load_events(), [])

    async def test_new_keys_test_again_and_close_the_alert_once_they_pass(self):
        self.book(701, 1)
        self.od.keys_rejected = True
        await self.start()

        self.od.keys_rejected = False
        self.assertTrue(await first_load.keys_saved(self.db, await self.fresh_clinic()))
        await self.db.commit()
        self.assertEqual((await self.load()).stage, "testing_keys")

        self.assertEqual(await self.start(), "loading")
        self.assertEqual(await self.open_alerts(), {})
        self.assertEqual(len(await self.first_load_events()), 1)

    async def test_an_answer_for_keys_replaced_meanwhile_is_not_kept(self):
        self.od.keys_rejected = True
        asked = self.od.list_operatories

        async def new_keys_saved_while_asking():
            clinic = await self.fresh_clinic()
            clinic.connection("practice").keys_changed_at = now() + timedelta(seconds=5)
            await first_load.keys_saved(self.db, clinic)
            await self.db.commit()
            return await asked()

        with patch.object(self.od, "list_operatories", new_keys_saved_while_asking):
            self.assertEqual(await self.start(), "keys changed")

        load = await self.load()
        self.assertEqual(load.stage, "testing_keys")  # the new keys' own test is due
        self.assertLessEqual(utc(load.test_at), now())
        self.assertEqual(await self.open_alerts(), {})


class NoAnswerTests(FirstLoadTestCase):
    async def test_asked_again_in_ten_minutes_and_the_team_told_after_an_hour(self):
        self.od.down = True

        self.assertEqual(await self.start(), "keys not tested")

        load = await self.load()
        self.assertEqual(load.stage, "testing_keys")
        self.assertAlmostEqual((utc(load.test_at) - now()).total_seconds(), 600, delta=5)
        self.assertIn("could not reach OpenDental", load.problem)
        self.assertEqual(await self.open_alerts(), {})  # not yet worth anyone's attention
        self.assertEqual(await self.start(), "not due")

        load.untested_since = now() - timedelta(hours=1, minutes=1)
        await self.db.commit()
        await self.due()
        await self.start()
        self.assertIn(first_load.FIRST_LOAD_WAITING, await self.open_alerts())
        self.email.assert_awaited_once()

        self.od.down = False
        await self.due()
        self.assertEqual(await self.start(), "done")
        self.assertEqual(await self.open_alerts(), {})

    async def test_a_crm_that_does_not_answer_holds_it_too(self):
        self.crm_timezone.side_effect = GhlUnavailableError("GoHighLevel is temporarily unavailable")

        self.assertEqual(await self.start(), "keys not tested")
        self.assertIn("could not reach GoHighLevel", (await self.load()).problem)

    async def test_a_read_that_fails_is_read_again_later_still_owed_from_the_first_try(self):
        self.book(701, 1)
        self.od.read_fails = True

        self.assertEqual(await self.start(), "read again later")

        load = await self.load()
        first_read = load.read_at
        self.assertEqual((load.stage, load.queued), ("loading", None))
        self.assertAlmostEqual((utc(load.test_at) - now()).total_seconds(), 600, delta=5)
        self.assertEqual(await self.start(), "not due")

        self.od.read_fails = False
        await self.due()
        self.assertEqual(await self.start(), "loading")
        load = await self.load()
        self.assertEqual((utc(load.read_at), load.queued), (utc(first_read), 1))

    async def test_a_second_job_while_one_is_testing_leaves_it_alone(self):
        asked = self.od.list_operatories
        seconds = []

        async def a_second_job_meanwhile():
            seconds.append(await first_load.run(self.db, self.clinic.id))
            return await asked()

        with patch.object(self.od, "list_operatories", a_second_job_meanwhile):
            await self.start()

        self.assertEqual(seconds, ["not due"])
        self.assertEqual(self.od.chair_reads, 1)

    async def test_a_job_already_testing_is_left_alone(self):
        load = await self.load()
        load.test_at = now() + first_load.TAKEN_FOR
        await self.db.commit()

        self.assertEqual(await self.start(), "not due")
        self.assertEqual(self.od.chair_reads, 0)


class SweepTests(FirstLoadTestCase):
    async def test_the_sweep_rings_keys_due_a_test_and_loads_being_copied(self):
        self.assertEqual(await first_load.due(self.db), [self.clinic.id])

        await self.due()
        load = await self.load()
        load.test_at = now() + timedelta(minutes=5)
        await self.db.commit()
        self.assertEqual(await first_load.due(self.db), [])  # its next test is not due yet

        load.stage = "loading"
        await self.db.commit()
        self.assertEqual(await first_load.due(self.db), [self.clinic.id])

        load.stage = "keys_wrong"
        await self.db.commit()
        self.assertEqual(await first_load.due(self.db), [])  # waits for new keys

        load.stage, load.test_at = "testing_keys", now()
        clinic = await self.fresh_clinic()
        clinic.is_disabled = True
        await self.db.commit()
        self.assertEqual(await first_load.due(self.db), [])

    async def test_the_sweep_job_rings_them(self):
        with patch.object(practice_changes, "look_after_changes", AsyncMock(return_value={"stopped": 0, "checked": 0})):
            await worker.sweep()
        self.ring.assert_awaited_once_with(self.clinic.id)


class CrmAlreadyHasItTests(FirstLoadTestCase):
    async def test_a_booking_the_crm_already_has_is_linked_not_made_again(self):
        contact = self.ghl.add_contact()
        mine = self.ghl.book_by_hand(contact, start=f"{day(3)}T09:00:00+00:00", end=f"{day(3)}T09:45:00+00:00",
                                     calendar="other")
        self.book(701, 3)  # 09:00 to 09:30 in chair 1, on "calendar"

        await self.start()
        await self.run_line()

        self.assertEqual(self.ghl.creates, [])
        row = await self.appointment(701)
        self.assertEqual(row.event_id, mine)
        [(event_id, update)] = self.ghl.updates  # brought to what OpenDental shows, quietly
        self.assertEqual((event_id, update.calendarId, update.toNotify), (mine, "calendar", False))
        self.assertEqual(self.ghl.appointments[mine]["endTime"], f"{day(3)}T09:30:00+00:00")
        self.assertEqual(row.status, SCHEDULED)

    async def test_one_already_shown_right_is_only_linked(self):
        contact = self.ghl.add_contact()
        mine = self.ghl.book_by_hand(contact, start=f"{day(3)}T09:00:00+00:00", end=f"{day(3)}T09:30:00+00:00")
        self.book(701, 3)

        await self.start()
        await self.run_line()

        self.assertEqual((self.ghl.creates, self.ghl.updates), ([], []))
        self.assertEqual((await self.appointment(701)).event_id, mine)

    async def test_one_linked_to_another_appointment_is_not_taken(self):
        contact = self.ghl.add_contact()
        self.ghl.book_by_hand(contact, start=f"{day(3)}T09:00:00+00:00", end=f"{day(3)}T09:30:00+00:00")
        self.book(701, 3)
        self.book(702, 3, chair=2)  # the same patient at the same time, in another chair

        await self.start()
        await self.run_line()

        self.assertEqual(len(self.ghl.creates), 1)  # the second finds the CRM's one taken
        self.assertNotEqual((await self.appointment(701)).event_id, (await self.appointment(702)).event_id)

    async def test_one_at_another_time_is_not_taken(self):
        contact = self.ghl.add_contact()
        self.ghl.book_by_hand(contact, start=f"{day(3)}T10:00:00+00:00", end=f"{day(3)}T10:30:00+00:00")
        self.book(701, 3)

        await self.start()
        await self.run_line()

        self.assertEqual(len(self.ghl.creates), 1)

    async def test_of_several_at_that_time_the_one_on_its_calendar_is_taken(self):
        contact = self.ghl.add_contact()
        self.ghl.book_by_hand(contact, start=f"{day(3)}T09:00:00+00:00", end=f"{day(3)}T09:30:00+00:00",
                              calendar="other")
        mine = self.ghl.book_by_hand(contact, start=f"{day(3)}T09:00:00+00:00", end=f"{day(3)}T09:30:00+00:00")
        self.book(701, 3)

        await self.start()
        await self.run_line()

        self.assertEqual(self.ghl.creates, [])
        self.assertEqual((await self.appointment(701)).event_id, mine)

    async def test_several_at_that_time_need_a_person(self):
        contact = self.ghl.add_contact()
        for _ in range(2):
            self.ghl.book_by_hand(contact, start=f"{day(3)}T09:00:00+00:00", end=f"{day(3)}T09:30:00+00:00")
        self.book(701, 3)

        await self.start()
        await self.run_line()

        self.assertEqual(self.ghl.creates, [])
        self.assertIn(CRM_DUPLICATES, await self.open_alerts())

    async def test_a_live_booking_is_never_matched(self):
        contact = self.ghl.add_contact()
        self.ghl.book_by_hand(contact, start=f"{day(3)}T09:00:00+00:00", end=f"{day(3)}T09:30:00+00:00")
        clinic = await self.fresh_clinic()
        clinic.connection("practice").first_load_done_at = now()
        await self.db.commit()

        await self.deliver(od_row(701, start=f"{day(3)} 09:00:00"))
        await self.run_line()

        self.assertEqual(len(self.ghl.creates), 1)  # as before: a live change books


class ProblemsTests(FirstLoadTestCase):
    async def test_one_alert_for_each_kind_of_problem_not_one_per_appointment(self):
        for patient in (201, 202, 203):
            self.od.patient_rows[patient] = {"PatNum": patient, "FName": "No", "LName": f"Phone{patient}",
                                             "Birthdate": "1990-01-01", "WirelessPhone": "", "Email": ""}
        for apt_num, patient in ((701, 201), (702, 202), (703, 203)):
            self.book(apt_num, 1, patient=patient, time=f"{apt_num - 690:02d}:00:00")

        await self.start()
        await self.run_line()

        no_phone = [alert for alert in await self.alerts() if alert.code == CONTACT_NO_PHONE]
        self.assertEqual(len(no_phone), 1)
        self.assertEqual(no_phone[0].subject_key, f"first_load:{CONTACT_NO_PHONE}")
        self.assertIn("first load could not be copied", no_phone[0].message)
        self.email.assert_awaited_once()
        self.assertEqual({e.processing_status for e in await self.first_load_events()}, {"needs_attention"})

        self.assertEqual(await self.start(), "done")  # retrying ones no longer hold it


class SettingsPageTests(FirstLoadTestCase):
    async def test_the_page_says_where_it_is(self):
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual(status["stage"], "testing_keys")
        self.assertIn("Testing the clinic's keys with OpenDental and GoHighLevel", status["message"])

        self.book(701, 1)
        self.book(702, 2)
        await self.start()
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["stage"], status["appointments"], status["left"]), ("loading", 2, 2))
        self.assertIn("2 of 2 left", status["message"])

        await self.run_line()
        await self.start()
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["stage"], status["left"]), ("done", 0))

    async def test_live_changes_starting_is_not_the_appointments_copied(self):
        # Codex review #7: GoHighLevel refused its key as the first load went through. Nothing
        # reached it, yet the page said every appointment was copied.
        self.book(701, 1)
        await self.start()
        self.ghl.keys_rejected = True
        await self.run_line()
        self.assertEqual(await self.start(), "done")  # live changes start: the failed one keeps its retries
        [event] = await self.first_load_events()
        self.assertEqual(event.processing_status, "needs_attention")

        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["stage"], status["appointments"], status["left"], status["failed"]),
                         ("loading", 1, 1, 0))
        self.assertIn("1 of 1 left. 1 of them could not be copied yet", status["message"])
        self.assertIn("New changes in OpenDental already go to GoHighLevel", status["message"])
        self.assertNotIn("were copied", status["message"])

        event.processing_status = "dead"  # its last retry failed too
        await self.db.commit()
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["stage"], status["appointments"], status["left"], status["failed"]),
                         ("incomplete", 1, 0, 1))
        self.assertIn("0 of the clinic's 1 appointments", status["message"])
        self.assertIn("1 could not be", status["message"])

    async def test_a_newer_change_going_through_instead_counts_as_copied(self):
        self.book(701, 1)
        self.book(702, 2)
        await self.start()
        await self.run_line()
        await self.start()
        [first, second] = await self.first_load_events()
        second.processing_status = "superseded"
        await self.db.commit()
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["stage"], status["left"], status["failed"]), ("done", 0, 0))
        self.assertIn("were copied", status["message"])

    async def test_rows_it_cannot_read_are_never_said_to_be_copied(self):
        # Review, 2026-12-16: left out and logged, while the page said every one was copied. Now held
        # for our team (services.quarantine; owner, 2026-12-16).
        self.book(701, 1)
        self.od.chairs[1].append({"AptNum": 704, "Op": 1, "AptDateTime": f"{day(1)} 10:00:00"})  # unreadable
        await self.start()
        self.assertEqual((await self.load()).unreadable, 1)
        [held] = (await self.db.scalars(select(QuarantinedRow))).all()
        self.assertEqual((held.source, held.state, held.clinic_id, held.provider),
                         ("first_load", "held", self.clinic.id, "opendental"))
        self.assertEqual(as_utc(held.first_load_read_at), as_utc((await self.load()).read_at))
        alert = (await self.open_alerts())[quarantine.QUARANTINED]
        self.assertEqual(alert.audience, "internal")  # ours: the dental system sent it, we could not read it
        self.assertIn("1 row(s) opendental sent that FumiSync could not read are held", alert.message)
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertIn("1 could not be read from OpenDental", status["message"])

        await self.run_line()
        self.assertEqual(await self.start(), "done")  # live changes start all the same
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["stage"], status["failed"], status["unreadable"]), ("incomplete", 0, 1))
        self.assertIn("1 of the clinic's 2 appointments", status["message"])
        self.assertIn("1 could not be read from OpenDental: FumiSync's team holds them", status["message"])
        self.assertNotIn("were copied from OpenDental to GoHighLevel.", status["message"])

    async def test_a_load_started_again_counts_only_its_own_appointments(self):
        # Review, 2026-12-16: the earlier load's failures were counted as the new one's.
        self.book(701, 1)
        await self.start()
        [old] = await self.first_load_events()
        old.processing_status = "dead"
        await self.db.commit()
        await self.run_line()
        await self.start()

        clinic = await self.fresh_clinic()
        clinic.connection("practice").first_load_done_at = None  # switched back on after 30 days
        await first_load.start_again(self.db, clinic)
        await self.db.commit()
        self.book(702, 2)
        await self.start()
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["appointments"], status["left"], status["failed"]), (2, 2, 0))
        self.assertNotIn("could not be", status["message"])

    def reader_refuses(self, apt_num):
        """A bug in FumiSync's reader for this appointment, until the block ends (fixed, deployed)."""
        from app.integrations.practice.opendental.events import OpenDentalEvents
        from app.domain.errors import UnexpectedAnswer
        real = OpenDentalEvents.to_change

        def refusing(reader, event):
            if event.get("row", {}).get("AptNum") == apt_num:
                raise UnexpectedAnswer("OpenDental sent an appointment without a readable AptDateTime")
            return real(reader, event)
        return patch.object(OpenDentalEvents, "to_change", refusing)

    async def test_a_held_row_replayed_once_the_reader_is_fixed_is_copied_as_the_first_loads(self):
        self.book(701, 1)
        self.book(704, 2, time="10:00:00")
        with self.reader_refuses(704):
            await self.start()
        [held] = (await self.db.scalars(select(QuarantinedRow))).all()
        self.assertEqual((await self.load()).unreadable, 1)
        await self.run_line()
        self.assertEqual(await self.start(), "done")  # live changes start all the same

        outcome = await quarantine.replay(self.db, held.id, quarantine.Whose(self.clinic.id), by="Funmi")
        self.assertEqual(outcome, "replaying")
        load = await self.load()
        self.assertEqual((load.unreadable, load.appointments, load.queued), (0, 2, 2))
        replayed = [event for event in await self.first_load_events() if event.replayed_at is not None]
        self.assertEqual(len(replayed), 1)
        # Dated when the load read the appointments: a live change made since is newer, and wins.
        self.assertEqual(as_utc(replayed[0].received_at), as_utc(load.read_at))
        await self.run_line()
        self.assertEqual(len(self.ghl.creates), 2)
        self.assertEqual((await quarantine.sweep(self.db))["recovered"], 1)
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual((status["stage"], status["unreadable"]), ("done", 0))

    async def test_a_load_started_again_replaces_the_earlier_loads_held_rows(self):
        self.book(704, 1)
        with self.reader_refuses(704):
            await self.start()
        [held] = (await self.db.scalars(select(QuarantinedRow))).all()
        held_id, clinic_id = held.id, self.clinic.id  # the replay's rollback expires every loaded row
        load = await self.load()
        load.read_at = now()  # a new load read the appointments anew
        await self.db.commit()
        outcome = await quarantine.replay(self.db, held_id, quarantine.Whose(clinic_id), by="Funmi")
        self.assertEqual(outcome, "superseded")
        held = await self.db.get(QuarantinedRow, held_id, populate_existing=True)
        self.assertEqual((held.state, held.payload), ("dropped", None))

    async def test_the_sweep_drops_the_held_rows_of_a_load_started_again(self):
        self.book(704, 1)
        with self.reader_refuses(704):
            await self.start()
        self.assertEqual((await quarantine.sweep(self.db))["superseded"], 0)  # still this load's
        load = await self.load()
        load.read_at = now()
        await self.db.commit()
        self.assertEqual((await quarantine.sweep(self.db))["superseded"], 1)
        [held] = (await self.db.scalars(select(QuarantinedRow).execution_options(populate_existing=True))).all()
        self.assertEqual((held.state, held.payload), ("dropped", None))

    async def test_a_wrong_key_shows_which(self):
        self.od.keys_rejected = True
        await self.start()
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual(status["stage"], "keys_wrong")
        self.assertIn("OpenDental keys are not correct", status["message"])

    async def test_keys_saved_while_it_copies_or_once_done_change_nothing(self):
        self.book(701, 1)
        await self.start()
        self.assertFalse(await first_load.keys_saved(self.db, await self.fresh_clinic()))
        await self.db.commit()
        self.assertEqual((await self.load()).stage, "loading")

        await self.run_line()
        await self.start()
        load = await self.load()
        load.stage = "keys_wrong"  # even a row out of step: the clinic's own record says it is done
        await self.db.commit()
        self.assertFalse(await first_load.keys_saved(self.db, await self.fresh_clinic()))
        await self.db.commit()
        self.assertEqual((await self.load()).stage, "keys_wrong")

    async def test_a_clinic_registered_before_says_how_to_start(self):
        await self.db.delete(await self.load())
        await self.db.commit()
        status = await first_load.status(self.db, await self.fresh_clinic())
        self.assertEqual(status["stage"], "not_started")
        self.assertTrue(await first_load.keys_saved(self.db, await self.fresh_clinic()))
        await self.db.commit()
        self.assertEqual((await self.load()).stage, "testing_keys")


class OpenDentalReadTests(unittest.IsolatedAsyncioTestCase):
    """The adapter's read: every page, each row as the webhook sends it."""

    class Client:
        def __init__(self, rows, *, ignores_offset=False):
            self.rows, self.ignores_offset, self.asked = rows, ignores_offset, []

        async def get_appointments_between(self, start, end, *, offset=0):
            self.asked.append((start, end, offset))
            at = 0 if self.ignores_offset else offset
            return self.rows[at:at + 100]

    async def test_every_page_is_read_and_each_row_comes_as_the_webhook_sends_it(self):
        rows = [od_row(n) for n in range(1, 251)]
        client = self.Client(rows)
        events = await OpenDentalPractice(client).scheduled_events(
            datetime(2026, 12, 9).date(), datetime(2027, 2, 7).date())
        self.assertEqual([offset for _, _, offset in client.asked], [0, 100, 200])
        self.assertEqual(client.asked[0][:2], ("2026-12-09", "2027-02-07"))
        self.assertEqual(len(events), 250)
        self.assertEqual(events[0], {"table": "Appointment", "row": rows[0]})

    async def test_one_that_ignores_offset_is_said_to_be_incomplete(self):
        client = self.Client([od_row(n) for n in range(1, 101)], ignores_offset=True)
        with self.assertRaises(IncompleteAnswer):
            await OpenDentalPractice(client).scheduled_events(datetime(2026, 12, 9).date(),
                                                              datetime(2027, 2, 7).date())


if __name__ == "__main__":
    unittest.main()
