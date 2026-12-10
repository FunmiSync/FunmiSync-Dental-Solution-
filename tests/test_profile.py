"""Changing your own name on Settings > Profile (owner, 2026-12-09): the sign-up rules, 2 to 80
characters, spaces tidied, no link or email address inside (names go into emails to others)."""
import unittest

from runtime_support import configure_test_environment
configure_test_environment()

from pydantic import ValidationError

from app.controllers.workspaces import workspace as routes
from app.schemas.api import change_full_name_request
from app.services.workspace_service import build_my_workspaces
from test_clinic_team import ClinicTeamTestCase, setUpModule, tearDownModule  # noqa: F401 (the module's guard)


class ChangeMyNameTests(ClinicTeamTestCase):
    async def change(self, user, name):
        return await routes.change_my_name(change_full_name_request(full_name=name), current_user=user, db=self.db)

    async def test_the_new_name_is_saved_tidied_and_shown(self):
        answer = await self.change(self.sade, "  Sade   Bello ")
        self.assertEqual((answer.full_name, answer.email), ("Sade Bello", "sade@clinic.example"))
        await self.db.refresh(self.sade)
        self.assertEqual(self.sade.full_name, "Sade Bello")
        self.assertEqual((await build_my_workspaces(self.db, user=self.sade))["full_name"], "Sade Bello")

    async def test_only_their_own_name_changes(self):
        await self.change(self.sade, "Sade Bello")
        await self.db.refresh(self.kemi)
        self.assertEqual(self.kemi.full_name, "kemi")

    async def test_a_name_that_breaks_the_sign_up_rules_is_refused(self):
        for name in ("S", "x" * 81, "Sade www.example.com", "sade@example.com", "Sade <b>", "   "):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                change_full_name_request(full_name=name)

    async def test_the_same_name_again_is_fine(self):
        self.assertEqual((await self.change(self.kemi, "kemi")).full_name, "kemi")


if __name__ == "__main__":
    unittest.main()
