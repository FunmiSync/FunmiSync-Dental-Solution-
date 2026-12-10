"""Ending a login session revokes every access token issued before it (SQLite only)."""
import unittest
from uuid import uuid4

from fastapi import Response

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import select, update

from local_database import close_local_session, local_session
from app.models.entities import Users
from app.services.auth.session import end_login_session

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


class LogoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        self.user = Users(id=uuid4(), full_name="Tola", email="tola@example.com", password="x", is_active=True,
                          token_version=1, refresh_jti="jti")
        self.db.add(self.user)
        await self.db.commit()

    async def saved(self):
        return (await self.db.execute(select(Users.token_version, Users.refresh_jti)
                                      .where(Users.id == self.user.id))).one()

    async def test_a_logout_revokes_the_tokens_issued_before_it(self):
        await end_login_session(user=self.user, response=Response(), db=self.db)
        self.assertEqual(tuple(await self.saved()), (2, None))

    async def test_two_logouts_at_the_same_moment_both_count(self):
        # Both requests loaded the user at version 1. The other one saved first, and a login
        # between the two got tokens carrying version 2.
        await self.db.execute(update(Users).where(Users.id == self.user.id).values(token_version=2)
                              .execution_options(synchronize_session=False))
        await self.db.commit()
        self.assertEqual(self.user.token_version, 1)  # this request's copy is out of date

        await end_login_session(user=self.user, response=Response(), db=self.db)
        self.assertEqual(tuple(await self.saved()), (3, None))  # the login in between is revoked too


if __name__ == "__main__":
    unittest.main()
