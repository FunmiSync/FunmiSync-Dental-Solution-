"""Switching a DSO's clinic back on (owner, 2026-12-09).

The DSO's admins and managers may, as they may switch it off. The same people are told as when it
was switched off: the DSO's owner by email, the DSO's team and the clinic's team in the bell, and
both logs. What they are told says what happens to the clinic's appointments: back within 30 days,
it goes on from where it stopped; off longer (or before its first load finished, or sharing its
DSO's database), it starts again like a new clinic. Either way, what the CRM sent while it was off
was turned away and must be saved again there.
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException
from sqlalchemy import select

from app.controllers.workspaces import dso_clinic_page as routes
from app.emails import messages
from app.infrastructure import line_queue
from app.models.entities import Audit_logs, RoleType
from app.services import clinic_switch_on, practice_changes
from app.services.errors import NotFound
from test_clinic_switched_off import SwitchOffTestCase, setUpModule, tearDownModule  # noqa: F401 (the module's guard)

CRM_NOTE = ("Anything booked or changed in GoHighLevel while it was off was not received: save it again in "
            "GoHighLevel to sync it.")
GOES_ON = "Its appointments are syncing again, starting with the changes made while it was off."
SAID = f"bisi switched Harbour back on. {GOES_ON} {CRM_NOTE}"
TOLD_CLINIC = f"Your DSO (bisi) switched Harbour back on. {GOES_ON} {CRM_NOTE}"


class SwitchOnTestCase(SwitchOffTestCase):
    """Harbour finished its first load long ago, then Bisi (a manager of Bright Smiles) switched
    it off; nobody was told of that here, so only what switching it on says is in the bell."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.rung = {name: AsyncMock() for name in ("resend", "first_load", "wake")}
        for active in (patch.object(line_queue, "ring_resend_practice_changes", self.rung["resend"]),
                       patch.object(line_queue, "ring_first_load", self.rung["first_load"]),
                       patch.object(line_queue, "wake_clinic", self.rung["wake"])):
            active.start()
            self.addCleanup(active.stop)
        self.harbour.connection("practice").first_load_done_at = datetime.now(timezone.utc) - timedelta(days=90)
        await self.db.commit()
        await self.switch_off()
        await self.forget_the_switch_off()

    async def forget_the_switch_off(self):
        from app.models.entities import OutboundEmail, UserNotification
        for row in (await self.db.scalars(select(UserNotification))).all() + \
                (await self.db.scalars(select(OutboundEmail))).all():
            await self.db.delete(row)
        await self.db.commit()
        self.emails_rung.reset_mock()

    async def switch_on(self, by=None, clinic=None):
        return await routes.enable_clinic_from_dso(self.dso.id, (clinic or self.harbour).id,
                                                   current_user=by or self.bisi, db=self.db)


class WhoMaySwitchItOnTests(SwitchOnTestCase):
    async def test_the_dsos_admins_and_managers_may(self):
        self.assertEqual((await self.switch_on(by=self.bisi)).sync, "catching_up")
        await self.switch_off()
        self.assertEqual((await self.switch_on(by=self.tola)).sync, "catching_up")

    async def test_dso_staff_and_the_clinics_own_team_may_not(self):
        for person in (self.dayo, self.kemi, self.sade, self.femi):
            with self.assertRaises(HTTPException, msg=person.full_name) as refused:
                await self.switch_on(by=person)
            self.assertEqual(refused.exception.status_code, 403)
        self.assertTrue((await self.db.get(type(self.harbour), self.harbour.id, populate_existing=True)).is_disabled)
        self.assertEqual(await self.notified(), [])

    async def test_the_clinic_row_offers_it_to_whoever_may_switch_it_off(self):
        from app.models.entities import RoleAssignment
        from app.services.dso_clinic_page_service import build_row_actions
        for role, may in ((RoleType.ADMIN, True), (RoleType.MANAGER, True), (RoleType.STAFF, False)):
            actions = build_row_actions(dso_role=RoleAssignment(role=role), clinic_role=None)
            self.assertEqual((actions.can_enable, actions.can_disable), (may, may), role)

    async def test_another_dsos_clinic_is_not_found_and_nobody_is_told(self):
        with self.assertRaises(NotFound):
            await dso_pages_enable(self, clinic=self.lagoon)
        self.assertEqual((await self.notified(), await self.emails()), ([], []))


async def dso_pages_enable(case, *, clinic):
    from app.services.dso_clinic_page_service import enable_dso_clinic
    return await enable_dso_clinic(case.db, dso_id=case.dso.id, clinic_id=clinic.id, enabled_by=case.bisi.id)


class WhoIsToldTests(SwitchOnTestCase):
    async def test_the_dso_owner_is_emailed_who_switched_it_on_when_and_what_happens(self):
        await self.switch_on()
        [(to, kind, data)] = await self.emails()
        self.assertEqual((to, kind), ("tola@clinic.example", "clinic_switched_on"))
        self.assertEqual((data["who"], data["who_email"], data["happens"], data["crm_note"]),
                         ("bisi", "bisi@clinic.example", GOES_ON, CRM_NOTE))
        self.assertTrue(data["when"].endswith("(Africa/Lagos)"), data["when"])
        self.emails_rung.assert_awaited_once()  # the worker sends it, after the commit
        email = messages.render(kind, data)
        self.assertEqual(email.subject, "Harbour was switched back on in FumiSync")
        self.assertIn(f"Hi tola, on {data['when']}, bisi (bisi@clinic.example) switched Harbour back on.", email.text)
        self.assertIn(GOES_ON, email.text)
        self.assertIn(CRM_NOTE, email.text)

    async def test_when_the_owner_switches_it_on_the_email_says_you(self):
        await self.switch_on(by=self.tola)
        [(_, kind, data)] = await self.emails()
        self.assertIsNone(data["who"])
        self.assertIn("you switched Harbour back on.", messages.render(kind, data).text)

    async def test_the_dso_team_and_the_clinic_team_are_told_in_the_bell(self):
        await self.switch_on()
        for person in (self.tola, self.bisi, self.dayo):
            self.assertEqual(await self.notices(person), [("clinic_switched_on", SAID, self.dso.id)], person.full_name)
        for person in (self.kemi, self.sade):
            self.assertEqual(await self.notices(person), [("clinic_switched_on", TOLD_CLINIC, None)], person.full_name)
        self.assertEqual((await self.bell(self.femi)).items, [])

    async def test_someone_on_both_teams_gets_the_dsos_notice_only(self):
        await self.role(self.bisi, self.harbour, RoleType.ADMIN)
        await self.switch_on()
        self.assertEqual(await self.notices(self.bisi), [("clinic_switched_on", SAID, self.dso.id)])

    async def test_both_logs_name_who_switched_it_on(self):
        await self.switch_on()
        rows = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "clinic_enabled"))).all()
        self.assertEqual([(row.actor_name, row.actor_email, row.clinic_id, row.dso_id, row.summary) for row in rows],
                         [("bisi", "bisi@clinic.example", self.harbour.id, self.dso.id,
                           "Switched the clinic Harbour back on")])

    async def test_the_answer_says_what_happens(self):
        answer = await self.switch_on()
        self.assertEqual((answer.id, answer.clinic_name, answer.status, answer.sync, answer.message),
                         (self.harbour.id, "Harbour", "active", "catching_up", f"{GOES_ON} {CRM_NOTE}"))

    async def test_a_clinic_already_on_tells_nobody_again(self):
        await self.switch_on()
        answer = await self.switch_on(by=self.tola)
        self.assertEqual((answer.sync, answer.message), ("already_on", "Harbour is already on."))
        self.assertEqual(len(await self.emails()), 1)
        self.assertEqual(len(await self.notices(self.kemi)), 1)
        self.rung["resend"].assert_awaited_once()
        self.emails_rung.assert_awaited_once()


class WhatHappensTests(SwitchOnTestCase):
    async def test_off_longer_than_30_days_everyone_is_told_it_starts_again(self):
        self.harbour.disabled_at = datetime.now(timezone.utc) - timedelta(days=31)
        await self.db.commit()
        answer = await self.switch_on()
        happens = ("It was off for more than 30 days, so it starts again like a new clinic: its keys are tested, "
                   "then its appointments of the next 60 days are copied.")
        self.assertEqual((answer.sync, answer.message), ("starting_again", f"{happens} {CRM_NOTE}"))
        self.assertEqual(await self.notices(self.kemi),
                         [("clinic_switched_on", f"Your DSO (bisi) switched Harbour back on. {happens} {CRM_NOTE}", None)])
        [(_, _, data)] = await self.emails()
        self.assertEqual(data["happens"], happens)

    async def test_a_clinic_sharing_its_dsos_database_starts_again_however_short_the_time(self):
        with patch.object(practice_changes, "shares_database", AsyncMock(return_value=True)):
            answer = await self.switch_on()
        self.assertEqual(answer.sync, "starting_again")
        self.assertTrue(answer.message.startswith(clinic_switch_on.SHARED_DATABASE + ", so it starts again"))
        self.rung["first_load"].assert_awaited_once_with(self.harbour.id)

    async def test_a_clinic_with_no_switch_off_time_starts_again(self):
        self.harbour.disabled_at = None  # switched off before the time was kept
        await self.db.commit()
        self.assertEqual((await self.switch_on()).sync, "starting_again")


if __name__ == "__main__":
    unittest.main()
