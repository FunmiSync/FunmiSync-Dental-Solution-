"""What only the real services can prove (Codex review, 2026-12-09).

- The lock that lets one FumiSync process at a time set up or stop a sending
  (app/infrastructure/work_lock.py): a PostgreSQL advisory lock, checked on PostgreSQL itself and
  through a transaction pooler, as production reaches Supabase (its pooler lends a server
  connection for one transaction only). The SQLite tests exercise only its in-process stand-in.
- The OpenDental pace (app/infrastructure/pacer.py) on a real Redis: its rules, and two separate
  processes taking turns, including two clinics of a DSO sharing one database with their own keys.
- The cache server (REDIS_CACHE_URL, owner 2026-12-17) set up as on Render: full, it drops cached
  pages and never the cache version numbers.

Skipped unless the services are given; docker-compose.test.yml starts them and says how:
FUMISYNC_TEST_POSTGRES_URL, FUMISYNC_TEST_POOLER_URL, FUMISYNC_TEST_REDIS_URL,
FUMISYNC_TEST_CACHE_REDIS_URL. Each "process" in
the lock tests is an engine of its own (its own pool), as the API and each worker have, with the
app's own connection settings (ASYNC_CONNECT_ARGS; no SSL on a local container).
"""
import asyncio
import os
import subprocess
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
CACHE_REDIS = os.environ.get("FUMISYNC_TEST_CACHE_REDIS_URL")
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



@unittest.skipUnless(REDIS, "needs FUMISYNC_TEST_REDIS_URL (docker-compose.test.yml)")
class WorkerProcessesTests(unittest.TestCase):
    """`python -m app.infrastructure.workers` itself (owner, 2026-12-10): two RQ workers on a real
    Redis, emails apart from the clinics' work; stopped together, restarted together."""

    def setUp(self):
        import signal
        from datetime import datetime, timezone
        from redis import Redis
        from app.infrastructure import line_queue
        self.signal = signal
        self.redis = Redis.from_url(REDIS)
        # No sweep: it would read a database these tests do not give the workers.
        self.redis.set(line_queue.SWEEP_KEY, "1", ex=120)
        self.addCleanup(self.redis.delete, line_queue.SWEEP_KEY)
        self.started_at = datetime.now(timezone.utc).replace(microsecond=0)
        env = {**os.environ, "REDIS_URL": REDIS, "redis_url": REDIS}
        self.process = subprocess.Popen([sys.executable, "-m", "app.infrastructure.workers"], cwd=ROOT, env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_all)

    def stop_all(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        for worker in self.ours():
            try:
                os.kill(worker.pid, self.signal.SIGKILL)
            except ProcessLookupError:
                pass

    def ours(self):
        from rq import Worker
        return [worker for worker in Worker.all(connection=self.redis)
                if worker.birth_date and worker.birth_date.replace(tzinfo=self.started_at.tzinfo) >= self.started_at
                and worker.hostname == os.uname().nodename]

    def wait_for(self, check, seconds=30):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = check()
            if found:
                return found
            time.sleep(0.2)
        self.fail("timed out")

    def started_workers(self):
        def both():
            workers = {tuple(worker.queue_names()): worker for worker in self.ours()}
            return workers if len(workers) == 2 else None
        return self.wait_for(both)

    def test_it_starts_an_email_worker_and_a_clinic_worker_and_stops_both_after_their_jobs(self):
        workers = self.started_workers()
        self.assertEqual(set(workers), {("account_emails", "alert_emails"), ("appointments",)})
        self.process.send_signal(self.signal.SIGTERM)  # a deploy
        self.assertEqual(self.process.wait(timeout=30), 0)
        self.assertEqual(self.wait_for(lambda: self.ours() == [] or None, seconds=10), True)

    def test_one_dying_stops_the_other_so_the_host_restarts_both(self):
        workers = self.started_workers()
        os.kill(workers[("account_emails", "alert_emails")].pid, self.signal.SIGKILL)
        self.assertEqual(self.process.wait(timeout=90), 1)
        clinics = workers[("appointments",)]
        self.wait_for(lambda: not _alive(clinics.pid), seconds=10)


def _alive(pid) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


GHL_TABLES = (  # just what f4a100000018 reads and writes
    "CREATE TABLE registered_clinics (id UUID PRIMARY KEY, crm_type VARCHAR NOT NULL)",
    "CREATE TABLE clinic_integrations (id UUID PRIMARY KEY, clinic_id UUID NOT NULL, kind VARCHAR NOT NULL, "
    "provider VARCHAR NOT NULL)",
    "CREATE TABLE inbound_events (id UUID PRIMARY KEY, clinic_id UUID NOT NULL, crm_type VARCHAR NOT NULL, "
    "processing_status VARCHAR NOT NULL, next_attempt_at TIMESTAMPTZ, failure_reason VARCHAR, processed_at TIMESTAMPTZ)",
)


@unittest.skipUnless(POSTGRES, "needs FUMISYNC_TEST_POSTGRES_URL (docker-compose.test.yml)")
class GhlNameMigrationTests(unittest.IsolatedAsyncioTestCase):
    """f4a100000018 on PostgreSQL itself (owner, 2026-12-10): GoHighLevel's old name renamed "ghl",
    the events older code saved under it retired unsent, never saved as anything else by a worker
    partway through the clinic's line."""

    async def asyncSetUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ghl_migration", ROOT / "alembic/versions/f4a100000018_ghl_name.py")
        self.migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.migration)
        self.engine = create_async_engine(POSTGRES, connect_args={**ASYNC_CONNECT_ARGS, "ssl": False})
        self.addAsyncCleanup(self.engine.dispose)
        self.schema = f"ghl_{uuid4().hex[:12]}"
        async with self.engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {self.schema}"))
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            for statement in GHL_TABLES:
                await connection.execute(text(statement))
        self.addAsyncCleanup(self.drop_schema)
        self.old, self.hubspot, self.new = uuid4(), uuid4(), uuid4()
        self.events = {}
        async with self.engine.begin() as connection:
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            for clinic, crm in ((self.old, "gohighlevel"), (self.hubspot, "hubspot"), (self.new, "ghl")):
                await connection.execute(text("INSERT INTO registered_clinics VALUES (:id, :crm)"), {"id": clinic, "crm": crm})
                await connection.execute(text("INSERT INTO clinic_integrations VALUES (:id, :clinic, 'crm', :crm)"),
                                         {"id": uuid4(), "clinic": clinic, "crm": crm})
                await connection.execute(text("INSERT INTO clinic_integrations VALUES (:id, :clinic, 'practice', 'opendental')"),
                                         {"id": uuid4(), "clinic": clinic})
            for name, clinic, crm, status in (
                    ("queued", self.old, "gohighlevel", "queued"), ("retrying", self.old, "gohighlevel", "retrying"),
                    ("processing", self.old, "gohighlevel", "processing"), ("dead", self.old, "gohighlevel", "dead"),
                    ("processed", self.old, "gohighlevel", "processed"),
                    ("hubspot", self.hubspot, "hubspot", "queued"), ("live", self.new, "ghl", "queued")):
                self.events[name] = uuid4()
                await connection.execute(text(
                    "INSERT INTO inbound_events (id, clinic_id, crm_type, processing_status, next_attempt_at) "
                    "VALUES (:id, :clinic, :crm, :status, now())"),
                    {"id": self.events[name], "clinic": clinic, "crm": crm, "status": status})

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

    async def migrate(self, step):
        async with self.engine.begin() as connection:
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            await connection.run_sync(self.alembic(step))

    async def rows(self, sql):
        async with self.engine.begin() as connection:
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            return (await connection.execute(text(sql))).all()

    async def event_states(self):
        names = {value: key for key, value in self.events.items()}
        return {names[row.id]: (row.crm_type, row.processing_status, row.next_attempt_at is None,
                                row.processed_at is not None, row.failure_reason)
                for row in await self.rows("SELECT * FROM inbound_events")}

    async def test_it_retires_the_old_open_events_renames_and_leaves_the_rest(self):
        await self.migrate(self.migration.upgrade)
        retired = ("ghl", "retired", True, True, self.migration.REASON)
        self.assertEqual(await self.event_states(), {
            "queued": retired, "retrying": retired, "processing": retired, "dead": retired,
            "processed": ("ghl", "processed", False, False, None),  # closed already: only renamed
            "hubspot": ("hubspot", "queued", False, False, None),  # another CRM: untouched
            "live": ("ghl", "queued", False, False, None),  # saved under the new name: sent as usual
        })
        self.assertEqual(sorted(await self.rows("SELECT crm_type FROM registered_clinics")),
                         [("ghl",), ("ghl",), ("hubspot",)])
        self.assertEqual(sorted(await self.rows("SELECT kind, provider FROM clinic_integrations")),
                         [("crm", "ghl"), ("crm", "ghl"), ("crm", "hubspot")] + [("practice", "opendental")] * 3)

        before = await self.event_states()
        await self.migrate(self.migration.downgrade)  # nothing reopened, nothing renamed back
        self.assertEqual(await self.event_states(), before)
        await self.migrate(self.migration.upgrade)  # and run again, nothing more changes
        self.assertEqual(await self.event_states(), before)

    async def test_it_waits_for_the_worker_on_the_clinic_so_a_retired_event_is_never_saved_as_retrying(self):
        from app.infrastructure.clinic_lock import lock_key
        self.assertEqual(self.migration.lock_key(self.old), lock_key(self.old))
        worker = await self.engine.connect()  # the worker's turn: the clinic's lock, as clinic_sync_lock takes it
        self.addAsyncCleanup(worker.close)
        self.assertTrue((await worker.execute(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                              {"key": lock_key(self.old)})).scalar_one())
        migrating = asyncio.create_task(self.migrate(self.migration.upgrade))
        await asyncio.sleep(1)
        self.assertFalse(migrating.done())  # it waits for the turn to end

        # The worker, partway through its turn, saves the event it was on as retrying.
        async with self.engine.begin() as connection:
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            await connection.execute(text("UPDATE inbound_events SET processing_status = 'retrying', "
                                          "next_attempt_at = now() WHERE id = :id"), {"id": self.events["queued"]})
        await worker.rollback()  # its turn ends, and with it the lock
        await asyncio.wait_for(migrating, 30)
        self.assertEqual((await self.event_states())["queued"][:2], ("ghl", "retired"))

        # Its next turn: the lock is free again.
        self.assertTrue((await worker.execute(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                              {"key": lock_key(self.old)})).scalar_one())
        await worker.rollback()


@unittest.skipUnless(POSTGRES, "needs FUMISYNC_TEST_POSTGRES_URL (docker-compose.test.yml)")
class AgreementsMigrationTests(NoticeMigrationTests):
    """f4a100000021 (who accepted FumiSync's agreements), run by Alembic on PostgreSQL itself, in a
    schema of its own: up, its rules (one acceptance per version, a BAA names one business, rows are
    final), and back down."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "agreements_migration", ROOT / "alembic/versions/f4a100000021_agreements.py")
        self.migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.migration)

    async def changed(self, connection, sql, **values) -> bool:
        from sqlalchemy.exc import DBAPIError
        try:
            async with connection.begin_nested():
                await connection.execute(text(sql), values)
        except DBAPIError as refused:
            self.assertIn("rows are final", str(refused))
            return False
        return True

    async def test_it_keeps_the_proof_final_and_reverses(self):
        from app.models.entities import AgreementAcceptance
        person, dso, clinic = uuid4(), uuid4(), uuid4()
        insert = ("INSERT INTO agreement_acceptances (document, version, user_id, signer_name, signer_email, "
                  "signer_title, dso_id, clinic_id, business_name) "
                  "VALUES (:document, :version, :user, 'Ada', 'ada@example.com', :title, :dso, :clinic, :business)")
        own = dict(document="terms", version="2026-12-15", user=person, title=None, dso=None, clinic=None, business=None)
        baa = dict(document="baa", version="2026-12-15", user=person, title="Owner", dso=dso, clinic=None,
                   business="Bright Smiles")
        async with self.engine.begin() as connection:
            await connection.execute(text(f"SET LOCAL search_path TO {self.schema}"))
            await connection.run_sync(self.alembic(self.migration.upgrade))
            columns = dict((await connection.execute(text(
                "SELECT column_name, is_nullable FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = 'agreement_acceptances'"), {"schema": self.schema})).all())
            self.assertEqual(columns, {column.name: "YES" if column.nullable else "NO"
                                       for column in AgreementAcceptance.__table__.columns})

            await connection.execute(text(insert), own)
            await connection.execute(text(insert), baa)
            self.assertTrue(await self.refused(connection, insert, **own))  # the same version twice
            self.assertTrue(await self.refused(connection, insert, **{**baa, "user": uuid4()}))  # a second signer
            await connection.execute(text(insert), {**own, "version": "2027-01-01"})  # a new version is a new row
            await connection.execute(text(insert), {**baa, "dso": None, "clinic": clinic, "business": "Lagoon"})
            for wrong in ({**baa, "title": None}, {**baa, "business": None}, {**baa, "dso": None},
                          {**baa, "dso": uuid4(), "clinic": uuid4()}, {**own, "dso": dso},
                          {**own, "document": "nda"}):
                self.assertTrue(await self.refused(connection, insert, **wrong), wrong)

            self.assertFalse(await self.changed(connection, "UPDATE agreement_acceptances SET version = '1999-01-01'"))
            self.assertFalse(await self.changed(connection, "DELETE FROM agreement_acceptances"))
            self.assertEqual((await connection.execute(text("SELECT count(*) FROM agreement_acceptances"))).scalar(), 4)

            await connection.run_sync(self.alembic(self.migration.downgrade))
            left = (await connection.execute(text(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = :schema "
                "AND table_name = 'agreement_acceptances'"), {"schema": self.schema})).scalar()
            self.assertEqual(left, 0)
            functions = (await connection.execute(text(
                "SELECT count(*) FROM pg_proc WHERE proname = 'agreement_acceptances_are_final'"))).scalar()
            self.assertEqual(functions, 0)

    # The notices' own tests are not run again here.
    test_it_adds_the_notices_keeps_every_alert_and_reverses = None
    test_receipts_let_a_notice_be_about_a_dsos_wallet_and_reverse = None


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------------------------ the cache server, full

@unittest.skipUnless(CACHE_REDIS, "needs FUMISYNC_TEST_CACHE_REDIS_URL (docker-compose.test.yml)")
class FullCacheServerTests(unittest.IsolatedAsyncioTestCase):
    """The cache server as on Render (volatile-lru; docker-compose.test.yml keeps it at 4 MB). Full,
    it must drop cached pages, never a version number (app/infrastructure/cache/versioned.py): a
    number dropped starts again at 0, and a page cached under an old number would be served as
    current. Version numbers have no lifetime, which is what keeps them out of volatile-lru's reach."""

    async def asyncSetUp(self):
        from redis.asyncio import Redis
        from app.infrastructure.cache import versioned
        self.versioned = versioned
        self.redis = Redis.from_url(CACHE_REDIS, decode_responses=True)
        await self.redis.flushdb()
        patcher = patch.object(versioned, "cache_redis", self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.redis.flushdb()
        await self.redis.aclose()

    async def test_full_it_drops_pages_and_keeps_every_version_number(self):
        self.assertEqual((await self.redis.config_get("maxmemory-policy"))["maxmemory-policy"], "volatile-lru")
        scopes = [f"clinic:{number}" for number in range(50)]
        for _ in range(3):
            await self.versioned.invalidate(*scopes)
        evicted_before = (await self.redis.info("stats"))["evicted_keys"]
        page = {"rows": "x" * 40_000}

        async def build():
            return page
        pages = 300  # about four times what the server holds
        for number in range(pages):
            self.assertEqual(await self.versioned.cached(scopes[number % 50], f"page:{number}", 600, build), page)

        self.assertGreater((await self.redis.info("stats"))["evicted_keys"], evicted_before)  # it was full
        self.assertLess(len(await self.redis.keys("page:*")), pages)
        for scope in scopes:
            self.assertEqual(await self.versioned.version_of(scope), "3", scope)

