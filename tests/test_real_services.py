"""What only the real services can prove (Codex review, 2026-12-09).

- The lock that lets one FumiSync process at a time set up or stop a sending
  (app/infrastructure/work_lock.py): a PostgreSQL advisory lock, checked on PostgreSQL itself and
  through a transaction pooler, as production reaches Supabase (its pooler lends a server
  connection for one transaction only). The SQLite tests exercise only its in-process stand-in.
- The OpenDental pace (app/infrastructure/pacer.py) on a real Redis: its rules, and two separate
  processes taking turns, including two clinics of a DSO sharing one database with their own keys.

Skipped unless the services are given; docker-compose.test.yml starts them and says how:
FUMISYNC_TEST_POSTGRES_URL, FUMISYNC_TEST_POOLER_URL, FUMISYNC_TEST_REDIS_URL. Each "process" in
the lock tests is an engine of its own (its own pool), as the API and each worker have, with the
app's own connection settings (ASYNC_CONNECT_ARGS; no SSL on a local container).
"""
import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.infrastructure import work_lock
from app.infrastructure.database import ASYNC_CONNECT_ARGS
from app.infrastructure.pacer import Pacer
from app.infrastructure.transaction_lock import lock_key
from app.services import practice_sending
from test_pacer import EVERY, SLACK, PaceRules

POSTGRES = os.environ.get("FUMISYNC_TEST_POSTGRES_URL")
POOLER = os.environ.get("FUMISYNC_TEST_POOLER_URL")
REDIS = os.environ.get("FUMISYNC_TEST_REDIS_URL")
ROOT = Path(__file__).resolve().parent.parent


class Busy(Exception):
    pass


class SlowFeed:
    """A dental system that takes its time setting up a sending: until released."""

    def __init__(self):
        self.entered, self.release, self.made = asyncio.Event(), asyncio.Event(), 0

    async def connect_feed(self, *, url, computer, start):
        self.entered.set()
        await self.release.wait()
        self.made += 1
        return SimpleNamespace(connected=True, problem=None, delivered_until=None)


class LockRules:
    """The lock's rules, on one PostgreSQL route. Subclasses give url."""

    url: str

    async def asyncSetUp(self):
        self.name = f"test-{uuid4()}"

    def process(self):
        """A session of an engine of its own: another FumiSync process."""
        engine = create_async_engine(self.url, connect_args={**ASYNC_CONNECT_ARGS, "ssl": False})
        session = async_sessionmaker(engine, expire_on_commit=False)()
        self.addAsyncCleanup(engine.dispose)
        self.addAsyncCleanup(session.close)
        return session

    async def taken(self, session, name=None) -> bool:
        try:
            async with work_lock.alone(session, name or self.name, busy=Busy):
                return True
        except Busy:
            return False

    async def test_a_second_process_is_refused_while_the_first_holds_it(self):
        api, worker = self.process(), self.process()
        async with work_lock.alone(api, self.name, busy=Busy):
            self.assertFalse(await self.taken(worker))
            self.assertTrue(await self.taken(worker, self.name + "-another-clinic"))  # never held up
        self.assertTrue(await self.taken(worker))  # free once the first is done

    async def test_an_error_inside_frees_it(self):
        api, worker = self.process(), self.process()
        with self.assertRaises(RuntimeError):
            async with work_lock.alone(api, self.name, busy=Busy):
                raise RuntimeError("OpenDental failed")
        self.assertTrue(await self.taken(worker))

    async def test_the_callers_own_commits_and_rollbacks_do_not_free_it(self):
        # The lock is on a connection of its own: the caller's session commits as it likes.
        api, worker = self.process(), self.process()
        async with work_lock.alone(api, self.name, busy=Busy):
            await api.execute(text("SELECT 1"))
            await api.commit()
            await api.execute(text("SELECT 1"))
            await api.rollback()
            self.assertFalse(await self.taken(worker))

    async def test_a_process_whose_connection_dies_frees_it_and_its_work_stands(self):
        # The process killed, or the network gone: the server ends its connection, and the lock
        # with it. The work it did meanwhile is not turned into a failure.
        api, worker, admin = self.process(), self.process(), self.process()
        holding, finish = asyncio.Event(), asyncio.Event()

        async def hold():
            async with work_lock.alone(api, self.name, busy=Busy):
                holding.set()
                await finish.wait()
            return "done"
        holder = asyncio.create_task(hold())
        await holding.wait()
        key = lock_key(self.name)
        killed = (await admin.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND granted "
            "AND classid = :high AND objid = :low"), {"high": (key >> 32) & 0xFFFFFFFF, "low": key & 0xFFFFFFFF})).all()
        await admin.commit()
        self.assertEqual(killed, [(True,)])
        self.assertTrue(await self.eventually_taken(worker))
        finish.set()
        with self.assertLogs("app.infrastructure.work_lock", "WARNING"):
            self.assertEqual(await holder, "done")

    async def test_a_process_that_hangs_holding_it_is_cut_off_by_the_server(self):
        # Not dead, its connection still open: the server ends the lock's idle transaction after
        # HOLD_AT_MOST (ten minutes in production; one second here).
        api, worker = self.process(), self.process()
        with patch.object(work_lock, "HOLD_AT_MOST", "1s"), \
                self.assertLogs("app.infrastructure.work_lock", "WARNING"):
            async with work_lock.alone(api, self.name, busy=Busy):
                self.assertFalse(await self.taken(worker))
                self.assertTrue(await self.eventually_taken(worker, within=5))

    async def eventually_taken(self, session, within=3.0) -> bool:
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if await self.taken(session):
                return True
            await asyncio.sleep(0.1)
        return False

    async def test_two_processes_setting_up_one_sending_make_it_once(self):
        # The whole path (practice_sending.ask_to_send): the second is told "busy", asked again soon.
        api, worker, feed = self.process(), self.process(), SlowFeed()
        url = f"https://fumisync.example/webhook/practice/opendental/{self.name}"
        asked = dict(url=url, computer="FRONTSERVER", system="OpenDental", clinic_id=uuid4(), start=None)
        first = asyncio.create_task(practice_sending.ask_to_send(api, feed, **asked))
        await asyncio.wait_for(feed.entered.wait(), timeout=10)
        try:  # a lock that let it in would wait on the slow system: fail in seconds, never hang
            second = await asyncio.wait_for(practice_sending.ask_to_send(worker, feed, **asked), timeout=10)
        finally:
            feed.release.set()
        self.assertEqual(second, practice_sending.Outcome(None, busy=True))
        self.assertTrue((await first).connected)
        self.assertEqual(feed.made, 1)


@unittest.skipUnless(POSTGRES, "needs FUMISYNC_TEST_POSTGRES_URL (docker-compose.test.yml)")
class PostgresLockTests(LockRules, unittest.IsolatedAsyncioTestCase):
    url = POSTGRES


@unittest.skipUnless(POOLER, "needs FUMISYNC_TEST_POOLER_URL (docker-compose.test.yml)")
class PoolerLockTests(LockRules, unittest.IsolatedAsyncioTestCase):
    """Through a transaction pooler: why the lock is a transaction's, held on its own connection."""
    url = POOLER


# ------------------------------------------------------------------ the pace, on a real Redis

@unittest.skipUnless(REDIS, "needs FUMISYNC_TEST_REDIS_URL (docker-compose.test.yml)")
class RealRedisPaceTests(PaceRules, unittest.IsolatedAsyncioTestCase):
    """Every rule of test_pacer, with the turns kept in a real Redis."""

    def setUp(self):
        super().setUp()
        from redis.asyncio import Redis
        self.redis = Redis.from_url(REDIS, decode_responses=True)
        self.run_id = uuid4().hex

    async def asyncTearDown(self):
        await self.redis.aclose()

    def pace(self, every=EVERY):
        self.count += 1
        return Pacer(f"real-{self.run_id}-{self.count}", every=every, redis=self.redis)

    async def test_nothing_is_left_in_redis_once_nobody_waits(self):
        pace = self.pace(every=0.05)
        await asyncio.gather(self.call(pace, "first"), self.call(pace, "second"))
        await asyncio.sleep(0.1)
        self.assertEqual(await self.redis.keys(f"pace:{pace.name}:*"), [])


CHILD = """
import asyncio, sys, time
from uuid import UUID
from runtime_support import configure_test_environment
configure_test_environment()
from redis.asyncio import Redis
from app.infrastructure.pacer import Pacer
from app.integrations.practice.opendental.client import database_pace

async def main(url, customer_key, dso, every, calls, at):
    redis = Redis.from_url(url, decode_responses=True)
    pace = Pacer(database_pace(customer_key, shared_by=UUID(dso)).name, every=float(every), redis=redis)
    await asyncio.sleep(max(0.0, float(at) - time.time()))  # both start together
    for _ in range(int(calls)):
        async with pace.turn(10.0):
            print(time.time(), flush=True)
    await redis.aclose()

asyncio.run(main(*sys.argv[1:]))
"""


@unittest.skipUnless(REDIS, "needs FUMISYNC_TEST_REDIS_URL (docker-compose.test.yml)")
class TwoProcessesTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_clinics_of_a_shared_database_in_two_processes_take_turns(self):
        # Harbour's worker and Marina's, each with its own customer key: one database, one pace.
        every, calls, dso, at = 0.2, 4, str(uuid4()), time.time() + 4
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "tests"), str(ROOT)])}
        children = [await asyncio.create_subprocess_exec(
            sys.executable, "-c", CHILD, REDIS, key, dso, str(every), str(calls), str(at), cwd=ROOT, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE) for key in ("harbour-key", "marina-key")]
        outputs = [await child.communicate() for child in children]
        for child, (_, err) in zip(children, outputs):
            self.assertEqual(child.returncode, 0, err.decode()[-2000:])
        starts = sorted(float(line) for out, _ in outputs for line in out.decode().split())
        self.assertEqual(len(starts), 2 * calls)
        gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
        self.assertGreaterEqual(min(gaps), every - SLACK, gaps)


# ------------------------------------------------------------------ a migration, on a real PostgreSQL

OLD_NOTIFICATIONS = (  # user_notifications as f4a100000002 made it, and what it points at
    "CREATE TABLE users (id UUID PRIMARY KEY)",
    'CREATE TABLE "Dsos" (id UUID PRIMARY KEY)',
    "CREATE TABLE registered_clinics (id UUID PRIMARY KEY)",
    "CREATE TABLE sync_alerts (id UUID PRIMARY KEY)",
    "CREATE TABLE user_notifications (user_id UUID NOT NULL REFERENCES users (id) ON DELETE CASCADE, "
    "alert_id UUID NOT NULL REFERENCES sync_alerts (id) ON DELETE CASCADE, "
    "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, read_at TIMESTAMP WITH TIME ZONE, "
    "id UUID DEFAULT gen_random_uuid() NOT NULL PRIMARY KEY, "
    "CONSTRAINT uq_user_notification_alert UNIQUE (user_id, alert_id))",
    "CREATE INDEX ix_user_notifications_user_created ON user_notifications (user_id, created_at)",
)


@unittest.skipUnless(POSTGRES, "needs FUMISYNC_TEST_POSTGRES_URL (docker-compose.test.yml)")
class NoticeMigrationTests(unittest.IsolatedAsyncioTestCase):
    """f4a100000012 (the bell's notices about a clinic), run by Alembic on PostgreSQL itself, in a
    schema of its own that is dropped after: up, its rules, and back down."""

    async def asyncSetUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "notice_migration", ROOT / "alembic/versions/f4a100000012_clinic_notices.py")
        self.migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.migration)
        self.engine = create_async_engine(POSTGRES, connect_args={**ASYNC_CONNECT_ARGS, "ssl": False})
        self.addAsyncCleanup(self.engine.dispose)
        self.schema = f"notices_{uuid4().hex[:12]}"
        async with self.engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {self.schema}"))
        self.addAsyncCleanup(self.drop_schema)

    async def drop_schema(self):
        async with self.engine.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {self.schema} CASCADE"))

    def alembic(self, step):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        def run(connection):
            with Operations.context(MigrationContext.configure(connection)):
                step()
        return run

    async def refused(self, connection, sql, **values) -> bool:
        from sqlalchemy.exc import IntegrityError
        try:
            async with connection.begin_nested():
                await connection.execute(text(sql), values)
        except IntegrityError:
            return True
        return False

    async def test_it_adds_the_notices_keeps_every_alert_and_reverses(self):
        from app.models.entities import UserNotification
        user, dso, clinic, alert = uuid4(), uuid4(), uuid4(), uuid4()
        notice = ("INSERT INTO user_notifications (user_id, kind, clinic_id, dso_id, message) "
                  "VALUES (:user, 'clinic_switched_off', :clinic, :dso, :message)")
        async with self.engine.begin() as connection:
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            for statement in OLD_NOTIFICATIONS:
                await connection.execute(text(statement))
            for table, row in (("users", user), ('"Dsos"', dso), ("registered_clinics", clinic), ("sync_alerts", alert)):
                await connection.execute(text(f"INSERT INTO {table} (id) VALUES (:id)"), {"id": row})
            await connection.execute(text("INSERT INTO user_notifications (user_id, alert_id) VALUES (:user, :alert)"),
                                     {"user": user, "alert": alert})

            await connection.run_sync(self.alembic(self.migration.upgrade))
            columns = dict((await connection.execute(text(
                "SELECT column_name, is_nullable FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = 'user_notifications'"), {"schema": self.schema})).all())
            self.assertEqual(columns, {column.name: "YES" if column.nullable else "NO"
                                       for column in UserNotification.__table__.columns})
            self.assertEqual((await connection.execute(text("SELECT kind FROM user_notifications"))).scalars().all(),
                             ["sync_alert"])  # every row saved before is an alert
            await connection.execute(text(notice), {"user": user, "clinic": clinic, "dso": dso, "message": "Off"})
            self.assertTrue(await self.refused(connection, notice, user=user, clinic=clinic, dso=dso, message=None))
            self.assertTrue(await self.refused(connection, notice, user=user, clinic=None, dso=dso, message="Off"))
            self.assertTrue(await self.refused(connection, notice, user=user, clinic=uuid4(), dso=dso, message="Off"))

            await connection.execute(text('DELETE FROM "Dsos"'))  # a deleted DSO takes its notices along
            self.assertEqual((await connection.execute(text("SELECT count(*) FROM user_notifications"))).scalar(), 1)
            await connection.execute(text("INSERT INTO user_notifications (user_id, kind, clinic_id, message) "
                                          "VALUES (:user, 'clinic_switched_off', :clinic, 'Off')"),
                                     {"user": user, "clinic": clinic})

            await connection.run_sync(self.alembic(self.migration.downgrade))
            left = (await connection.execute(text("SELECT user_id, alert_id FROM user_notifications"))).all()
            self.assertEqual(left, [(user, alert)])  # the notices go; the alerts stay
            self.assertTrue(await self.refused(connection, "INSERT INTO user_notifications (user_id) VALUES (:user)",
                                               user=user))  # alert_id required again

    async def test_receipts_let_a_notice_be_about_a_dsos_wallet_and_reverse(self):
        """f4a100000017 on top of f4a100000012: a notice about a DSO's own wallet has no clinic;
        a top-up keeps who started it and ToroForge's fee."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "receipts_migration", ROOT / "alembic/versions/f4a100000017_funding_receipts.py")
        receipts = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(receipts)
        user, payer, dso, clinic, payment = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
        notice = ("INSERT INTO user_notifications (user_id, kind, clinic_id, dso_id, message) "
                  "VALUES (:user, 'wallet_topped_up', :clinic, :dso, :message)")
        async with self.engine.begin() as connection:
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            for statement in OLD_NOTIFICATIONS:
                await connection.execute(text(statement))
            await connection.execute(text("CREATE TABLE payment_transactions (id UUID PRIMARY KEY)"))
            for table, row in (("users", user), ("users", payer), ('"Dsos"', dso), ("registered_clinics", clinic)):
                await connection.execute(text(f"INSERT INTO {table} (id) VALUES (:id)"), {"id": row})
            await connection.run_sync(self.alembic(self.migration.upgrade))
            self.assertTrue(await self.refused(connection, notice, user=user, clinic=None, dso=dso, message="Up"))

            await connection.run_sync(self.alembic(receipts.upgrade))
            await connection.execute(text(notice), {"user": user, "clinic": None, "dso": dso, "message": "Up"})
            await connection.execute(text(notice), {"user": user, "clinic": clinic, "dso": None, "message": "Up"})
            self.assertTrue(await self.refused(connection, notice, user=user, clinic=None, dso=None, message="Up"))
            self.assertTrue(await self.refused(connection, notice, user=user, clinic=None, dso=dso, message=None))
            await connection.execute(text("INSERT INTO payment_transactions (id, started_by_user_id, provider_fee_minor) "
                                          "VALUES (:id, :payer, 1393)"), {"id": payment, "payer": payer})
            await connection.execute(text("DELETE FROM users WHERE id = :payer"), {"payer": payer})
            self.assertEqual((await connection.execute(text(  # the top-up stays when its payer's account goes
                "SELECT started_by_user_id, provider_fee_minor FROM payment_transactions"))).one(), (None, 1393))

            await connection.run_sync(self.alembic(receipts.downgrade))
            left = (await connection.execute(text("SELECT clinic_id FROM user_notifications"))).scalars().all()
            self.assertEqual(left, [clinic])  # the DSO's wallet notice goes; the clinic's stays
            self.assertTrue(await self.refused(connection, notice, user=user, clinic=None, dso=dso, message="Up"))
            columns = (await connection.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = 'payment_transactions'"), {"schema": self.schema})).scalars()
            self.assertEqual(list(columns), ["id"])


if __name__ == "__main__":
    unittest.main()
