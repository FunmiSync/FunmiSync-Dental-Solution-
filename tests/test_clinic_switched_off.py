"""Who is told when a DSO switches one of its clinics off (owner, 2026-12-09).

The DSO's owner (who created it, its only admin) gets an email. Everyone on the DSO's team
(owner, managers, staff) gets a notice in the bell with the same words; everyone on the
clinic's own team gets "Your DSO (...) switched off ...". The clinic's team keeps its access.
"""
import unittest
from datetime import timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.emails import messages
from app.infrastructure import line_queue
from app.models.entities import Audit_logs, Dso, OutboundEmail, RoleAssignment, RoleType, ScopeType, UserNotification
from app.security.encryption import decode_json_secret
from app.services import dso_clinic_page_service as dso_pages
from app.services.errors import NotFound
from app.services import notification_service
from test_clinic_team import ClinicTeamTestCase, setUpModule, tearDownModule  # noqa: F401 (the module's guard)

SAID = "bisi switched off Harbour. Its appointments have stopped syncing."
TOLD_CLINIC = "Your DSO (bisi) switched off Harbour. Its appointments have stopped syncing."


class SwitchOffTestCase(ClinicTeamTestCase):
    """Bright Smiles (Tola owns it) also has Bisi, a manager, and Dayo, staff, on its team.
    Harbour's team is Kemi (admin) and Sade (staff); Femi runs Lagoon, a stand-alone clinic."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bisi = await self.user("bisi")
        await self.dso_role(self.bisi, RoleType.MANAGER)
        self.dayo = await self.user("dayo")
        await self.dso_role(self.dayo, RoleType.STAFF)
        self.harbour.clinic_timezone = "Africa/Lagos"
        await self.db.commit()
        self.emails_rung = AsyncMock()
        for active in (patch.object(dso_pages, "invalidate_dso_clinic_list_cache", AsyncMock()),
                       patch.object(line_queue, "ring_stop_practice_changes", AsyncMock()),
                       patch.object(line_queue, "ring_account_emails", self.emails_rung)):
            active.start()
            self.addCleanup(active.stop)

    async def switch_off(self, by=None, clinic=None):
        return await dso_pages.disable_dso_clinic(self.db, dso_id=self.dso.id, clinic_id=(clinic or self.harbour).id,
                                                  disabled_by=(by or self.bisi).id)

    async def emails(self):
        rows = (await self.db.scalars(select(OutboundEmail).order_by(OutboundEmail.created_at))).all()
        return [(row.to_email, row.kind, decode_json_secret(row.data)) for row in rows]

    async def notices(self, user):
        return [(item.kind, item.message, item.dso_id) for item in (await self.bell(user)).items]

    async def leaves_dso(self, user):
        for role in (await self.db.scalars(select(RoleAssignment).where(
                RoleAssignment.user_id == user.id, RoleAssignment.dso_id == self.dso.id))).all():
            role.is_active = False
        await self.db.commit()


class WhoIsEmailedTests(SwitchOffTestCase):
    async def test_the_dso_owner_is_emailed_who_switched_it_off_and_when(self):
        await self.switch_off()
        [(to, kind, data)] = await self.emails()
        self.assertEqual((to, kind), ("tola@clinic.example", "clinic_switched_off"))
        self.assertEqual((data["name"], data["who"], data["who_email"], data["clinic"], data["sending"]),
                         ("tola", "bisi", "bisi@clinic.example", "Harbour", None))
        off = self.harbour.disabled_at.replace(tzinfo=self.harbour.disabled_at.tzinfo or timezone.utc)
        local = off.astimezone(ZoneInfo("Africa/Lagos"))  # the clinic's own time: an hour ahead of UTC
        self.assertEqual(data["when"], f"{local.day} {local:%B %Y} at {local:%H:%M} (Africa/Lagos)")
        self.emails_rung.assert_awaited_once()  # the worker sends it, after the commit
        email = messages.render(kind, data)
        self.assertIn("Hi tola, bisi (bisi@clinic.example) switched off Harbour on", email.text)
        self.assertIn("Its appointments have stopped syncing.", email.text)

    async def test_when_the_owner_switches_it_off_the_email_says_you(self):
        await self.switch_off(by=self.tola)
        [(_, kind, data)] = await self.emails()
        self.assertIsNone(data["who"])
        self.assertIn("Hi tola, you switched off Harbour on", messages.render(kind, data).text)

    async def test_nobody_else_is_emailed(self):
        await self.switch_off()
        self.assertEqual([to for to, _, _ in await self.emails()], ["tola@clinic.example"])

    async def test_a_deactivated_owner_is_not_emailed_but_the_teams_are_still_told(self):
        self.tola.is_active = False
        await self.db.commit()
        await self.switch_off()
        self.assertEqual(await self.emails(), [])
        self.assertEqual(await self.notices(self.bisi), [("clinic_switched_off", SAID, self.dso.id)])


class WhoSeesItInTheBellTests(SwitchOffTestCase):
    async def test_everyone_on_the_dso_team_gets_the_same_words(self):
        await self.switch_off()
        for person in (self.tola, self.bisi, self.dayo):
            self.assertEqual(await self.notices(person), [("clinic_switched_off", SAID, self.dso.id)], person.full_name)

    async def test_everyone_on_the_clinics_team_is_told_their_dso_did_it(self):
        await self.switch_off()
        for person in (self.kemi, self.sade):
            self.assertEqual(await self.notices(person), [("clinic_switched_off", TOLD_CLINIC, None)], person.full_name)
        [item] = (await self.bell(self.kemi)).items
        self.assertEqual((item.clinic_id, item.clinic_name, item.problem, item.resolved_at),
                         (self.harbour.id, "Harbour", "clinic_switched_off", None))

    async def test_nobody_outside_both_teams_is_told(self):
        ex_member = await self.user("ex")
        await self.dso_role(ex_member, RoleType.STAFF)
        await self.leaves_dso(ex_member)
        await self.switch_off()
        self.assertEqual(await self.notified(), sorted(["tola", "bisi", "dayo", "kemi", "sade"]))
        self.assertEqual((await self.bell(self.femi)).items, [])

    async def test_another_dsos_team_is_not_told_and_does_not_see_it(self):
        other_owner = await self.user("other")
        other = Dso(id=uuid4(), name="Other Smiles", user_id=other_owner.id)
        self.db.add(other)
        await self.db.commit()
        self.db.add(RoleAssignment(id=uuid4(), user_id=other_owner.id, scope_type=ScopeType.DSO, role=RoleType.ADMIN,
                                   dso_id=other.id, is_active=True))
        await self.db.commit()
        await self.switch_off()
        self.assertNotIn("other", await self.notified())
        # Nor would a row written for them show: a DSO notice is read through its own DSO's roles.
        self.db.add(UserNotification(id=uuid4(), user_id=other_owner.id, kind="clinic_switched_off",
                                     clinic_id=self.harbour.id, dso_id=self.dso.id, message=SAID))
        await self.db.commit()
        self.assertEqual((await self.bell(other_owner)).items, [])

    async def test_someone_on_both_teams_gets_the_dsos_notice_only(self):
        await self.role(self.bisi, self.harbour, RoleType.ADMIN)  # a manager who runs the clinic too
        await self.switch_off()
        self.assertEqual(await self.notices(self.bisi), [("clinic_switched_off", SAID, self.dso.id)])

    async def test_a_deactivated_member_is_not_told(self):
        self.sade.is_active = self.dayo.is_active = False  # one on each team
        await self.db.commit()
        await self.switch_off()
        self.assertEqual(await self.notified(), sorted(["tola", "bisi", "kemi"]))

    async def test_switching_it_off_again_tells_nobody_twice(self):
        await self.switch_off()
        await self.switch_off(by=self.tola)
        self.assertEqual(len(await self.emails()), 1)
        self.assertEqual(len(await self.notices(self.kemi)), 1)
        self.assertEqual(len(await self.notices(self.tola)), 1)

    async def test_switching_off_another_dsos_clinic_is_refused_and_tells_nobody(self):
        with self.assertRaises(NotFound):
            await self.switch_off(clinic=self.lagoon)
        self.assertEqual((await self.notified(), await self.emails()), ([], []))


class WhileOnTheTeamTests(SwitchOffTestCase):
    async def test_leaving_the_dso_hides_the_dsos_notice_and_coming_back_shows_it_again(self):
        await self.switch_off()
        [notice] = (await self.bell(self.dayo)).items
        await self.leaves_dso(self.dayo)
        page = await self.bell(self.dayo)
        self.assertEqual((page.items, page.unread), ([], 0))
        with self.assertRaises(NotFound):
            await notification_service.mark_notification_read(self.db, user_id=self.dayo.id, notification_id=notice.id)
        self.assertEqual(await notification_service.mark_all_read(self.db, user_id=self.dayo.id), 0)
        await self.dso_role(self.dayo, RoleType.STAFF)
        self.assertEqual((await self.bell(self.dayo, unread_only=True)).unread, 1)

    async def test_leaving_the_clinic_hides_the_clinics_notice(self):
        await self.switch_off()
        await self.leaves(self.sade, self.harbour)
        page = await self.bell(self.sade)
        self.assertEqual((page.items, page.unread), ([], 0))
        self.assertEqual(await notification_service.mark_all_read(self.db, user_id=self.sade.id), 0)

    async def test_a_clinic_role_does_not_show_the_dsos_notice(self):
        # Sent to the DSO's team: someone only on the clinic's team never reads it as theirs.
        await self.switch_off()
        await self.leaves_dso(self.bisi)
        await self.role(self.bisi, self.harbour, RoleType.ADMIN)
        self.assertEqual((await self.bell(self.bisi)).items, [])

    async def test_a_dso_role_does_not_show_the_clinics_notice(self):
        await self.switch_off()
        await self.leaves(self.kemi, self.harbour)
        await self.dso_role(self.kemi, RoleType.MANAGER)
        self.assertEqual((await self.bell(self.kemi)).items, [])

    async def test_notices_and_alerts_share_the_bell_and_both_ways_of_marking_read(self):
        await self.alert(self.harbour)
        await self.switch_off()
        page = await self.bell(self.kemi)
        self.assertEqual(sorted(item.kind for item in page.items), ["clinic_switched_off", "sync_alert"])
        self.assertEqual(page.unread, 2)
        notice = next(item for item in page.items if item.kind == "clinic_switched_off")
        read = await notification_service.mark_notification_read(self.db, user_id=self.kemi.id, notification_id=notice.id)
        self.assertEqual((read.kind, read.message, read.read_at is not None), ("clinic_switched_off", TOLD_CLINIC, True))
        self.assertEqual(await notification_service.mark_all_read(self.db, user_id=self.kemi.id), 1)
        self.assertEqual((await self.bell(self.kemi)).unread, 0)

    async def test_marking_read_is_for_the_reader_only(self):
        await self.switch_off()
        [notice] = (await self.bell(self.kemi)).items
        with self.assertRaises(NotFound):
            await notification_service.mark_notification_read(self.db, user_id=self.sade.id, notification_id=notice.id)
        self.assertEqual((await self.bell(self.kemi)).unread, 1)


class AfterSwitchOffTests(SwitchOffTestCase):
    async def test_the_clinics_team_can_still_open_it(self):
        await self.switch_off()
        self.assertTrue(await self.can_open(self.kemi, self.harbour))
        self.assertTrue(await self.can_open(self.sade, self.harbour))

    async def test_both_logs_name_who_switched_it_off(self):
        await self.switch_off()
        rows = (await self.db.scalars(select(Audit_logs).where(Audit_logs.action == "clinic_disabled"))).all()
        self.assertEqual([(row.actor_name, row.actor_email, row.clinic_id, row.dso_id) for row in rows],
                         [("bisi", "bisi@clinic.example", self.harbour.id, self.dso.id)])

    async def test_a_notice_always_has_a_clinic_and_words(self):
        kemi, harbour = self.kemi.id, self.harbour.id  # read before a rollback expires them
        for missing in (dict(clinic_id=None, message="Harbour was switched off"), dict(clinic_id=harbour)):
            self.db.add(UserNotification(id=uuid4(), user_id=kemi, kind="clinic_switched_off", **missing))
            with self.assertRaises(IntegrityError, msg=missing):
                await self.db.commit()
            await self.db.rollback()


if __name__ == "__main__":
    unittest.main()
