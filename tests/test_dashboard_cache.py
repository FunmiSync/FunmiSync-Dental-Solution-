"""The Overview's cache (infrastructure.cache.refreshing): served at once, built once, never in
a crowd (owner, 2026-12-15: "I don't want everybody requesting the dashboard at the same time
bringing down the server").

Redis is fakeredis, running the cache's Lua as Redis would. "Another server" is played by the
test: it holds the build lock or writes a copy the way another process would."""
import asyncio
import json
import logging
import threading
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import Response
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.infrastructure.cache import dashboard_cache, refreshing, versioned
from app.infrastructure.cache.dso_clinic_page_cache import invalidate_dso_clinic_list_cache
from local_database import close_local_session, local_session
from app.models.entities import Appointments, Dso, Patients, RegisteredClinics, Users
from app.security.encryption import encrypt_secret, hash_lookup
from app.services import clinic_settings, dashboard_service as dashboard
from clinic_rows import connections

try:
    from fakeredis import FakeAsyncRedis
    import lupa  # noqa: F401  (fakeredis runs Lua scripts with it)
except ImportError:
    FakeAsyncRedis = None

FRESH = 60


class Clock:
    """The cache's clock, moved by hand. Redis keeps its own (real) time for the locks."""

    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Builds:
    """A build that counts its runs and how many ran at once; `gate` holds them until opened."""

    def __init__(self, value="v", *, fail=False):
        self.value, self.fail = value, fail
        self.runs = self.running = self.most_at_once = 0
        self.gate = None

    async def __call__(self):
        self.runs += 1
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            if self.gate is not None:
                await self.gate.wait()
            else:
                await asyncio.sleep(0)
            if self.fail:
                raise RuntimeError("the database went away")
            return {"value": f"{self.value}{self.runs}"}
        finally:
            self.running -= 1


class RedisDown:
    """Every command fails as when Redis cannot be reached."""

    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            raise RedisConnectionError("Redis is down")
        return fail


@unittest.skipIf(FakeAsyncRedis is None, 'needs pip install "fakeredis[lua]"')
class CacheTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.redis = FakeAsyncRedis(decode_responses=True)
        self.clock = Clock()
        for target, value in ((versioned, self.redis), (refreshing, self.redis)):
            patcher = patch.object(target, "cache_redis", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("_clock", self.clock), ("POLL_EVERY", 0.01), ("LOCK_SECONDS", 0.3),
                            ("KEEP_ALIVE_EVERY", 0.1), ("REST_AFTER_FAILURE", 0.3)):
            patcher = patch.object(refreshing, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        refreshing.STATS.reset()

    async def copy(self, build, *, key="page", scope="scope", fresh=FRESH, line="clinic"):
        return await refreshing.copy_of(scope, key, fresh_seconds=fresh, line=line, build=build)

    async def settle(self):
        """Let builds running behind the scenes finish."""
        for _ in range(100):
            await asyncio.sleep(0.01)
            if not refreshing.building_now():
                return
        self.fail("a background build never finished")


class OneBuildTests(CacheTestCase):
    async def test_ten_people_opening_it_at_once_cause_one_build(self):
        build = Builds()
        build.gate = asyncio.Event()
        people = [asyncio.create_task(self.copy(build)) for _ in range(10)]
        await asyncio.sleep(0.05)
        build.gate.set()
        copies = await asyncio.gather(*people)
        self.assertEqual(build.runs, 1)
        self.assertEqual({c.value["value"] for c in copies}, {"v1"})

    async def test_a_fresh_copy_is_served_without_a_build(self):
        build = Builds()
        await self.copy(build)
        self.clock.now += FRESH * 0.8
        copy = await self.copy(build)
        self.assertEqual((build.runs, copy.value["value"], copy.refreshing), (1, "v1", False))

    async def test_a_build_in_another_server_is_waited_for_never_repeated(self):
        # The other server's build takes longer than the lock's own time: it keeps the lock alive.
        lock = await self.lock_for("page")
        await self.redis.set(lock, "other server", px=300)
        build = Builds()
        waiting = asyncio.create_task(self.copy(build))
        for _ in range(8):
            await asyncio.sleep(0.1)
            await self.redis.pexpire(lock, 300)
        self.assertFalse(waiting.done())
        await refreshing.write_copy(await self.entry_for("page"), {"value": "theirs"}, built=self.clock.now,
                                    fresh_seconds=FRESH)
        await self.redis.delete(lock)
        copy = await waiting
        self.assertEqual((copy.value["value"], build.runs), ("theirs", 0))

    async def test_the_lock_is_kept_alive_for_as_long_as_the_build_runs(self):
        build = Builds()
        build.gate = asyncio.Event()
        task = asyncio.create_task(self.copy(build))
        await asyncio.sleep(1.0)  # more than three times the lock's own 0.3 s
        self.assertTrue(await self.redis.exists(await self.lock_for("page")))
        build.gate.set()
        await task
        self.assertFalse(await self.redis.exists(await self.lock_for("page")))

    async def test_when_a_builder_dies_the_next_request_builds_once(self):
        await self.redis.set(await self.lock_for("page"), "a server that stopped", px=200)
        build = Builds()
        copies = await asyncio.gather(*(self.copy(build) for _ in range(5)))
        self.assertEqual(build.runs, 1)
        self.assertEqual({c.value["value"] for c in copies}, {"v1"})

    async def test_everyone_still_gets_the_copy_when_the_first_asker_leaves(self):
        build = Builds()
        build.gate = asyncio.Event()
        first = asyncio.create_task(self.copy(build))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(self.copy(build))
        await asyncio.sleep(0.02)
        first.cancel()  # the browser tab was closed
        build.gate.set()
        self.assertEqual((await second).value["value"], "v1")
        self.assertEqual(build.runs, 1)
        self.assertEqual((await self.copy(build)).value["value"], "v1")  # and it was kept

    async def test_a_failed_first_build_reaches_everyone_waiting_and_the_next_request_tries_again(self):
        build = Builds(fail=True)
        with self.assertLogs(refreshing.logger, logging.ERROR) as logs:
            results = await asyncio.gather(*(self.copy(build) for _ in range(4)), return_exceptions=True)
        self.assertEqual(len(logs.records), 1)  # one build, one failure logged
        self.assertTrue(all(isinstance(r, RuntimeError) for r in results))
        self.assertEqual(build.runs, 1)
        build.fail = False
        self.assertEqual((await self.copy(build)).value["value"], "v2")

    async def test_a_request_gives_up_after_waiting_too_long_but_the_build_goes_on(self):
        build = Builds()
        build.gate = asyncio.Event()
        with patch.object(refreshing, "WAIT_AT_MOST", 0.1):
            with self.assertRaises(refreshing.CopyTimedOut):
                await self.copy(build)
        build.gate.set()
        await self.settle()
        self.assertEqual(((await self.copy(build)).value["value"], build.runs), ("v1", 1))

    async def lock_for(self, key, scope="scope"):
        return f"{await self.entry_for(key, scope)}:building"

    async def entry_for(self, key, scope="scope"):
        return f"{key}:v{await versioned.version_of(scope)}"


class OldCopyTests(CacheTestCase):
    async def test_an_old_copy_is_served_at_once_and_refreshed_once_behind_the_scenes(self):
        build = Builds()
        await self.copy(build)
        self.clock.now += FRESH * 1.2
        build.gate = asyncio.Event()
        copies = await asyncio.gather(*(self.copy(build) for _ in range(10)))  # nobody waits for the gate
        self.assertEqual({(c.value["value"], c.refreshing) for c in copies}, {("v1", True)})
        build.gate.set()
        await self.settle()
        self.assertEqual(build.runs, 2)
        newer = await self.copy(build)
        self.assertEqual((newer.value["value"], newer.refreshing), ("v2", False))

    async def test_a_copy_kept_too_long_is_rebuilt_before_answering(self):
        build = Builds()
        await self.copy(build)
        self.clock.now += FRESH * refreshing.KEEP_TIMES * 1.2
        copy = await self.copy(build)
        self.assertEqual((copy.value["value"], copy.refreshing), ("v2", False))

    async def test_bigger_ranges_stay_fresh_longer_and_copies_do_not_go_old_together(self):
        week, year = Builds("week"), Builds("year")
        await self.copy(week, key="7", fresh=60)
        await self.copy(year, key="365", fresh=900)
        self.clock.now += 70
        self.assertTrue((await self.copy(week, key="7", fresh=60)).refreshing)
        self.assertFalse((await self.copy(year, key="365", fresh=900)).refreshing)
        await self.settle()
        # Thirty copies made at the same moment go old over ±10% of their fresh time.
        fresh_until = []
        for n in range(30):
            await self.copy(Builds(), key=f"jitter-{n}", fresh=100)
            fresh_until.append((await refreshing.read_copy(f"jitter-{n}:v0"))["fresh_until"] - self.clock.now)
        self.assertTrue(all(90 <= seconds <= 110 for seconds in fresh_until))
        self.assertGreater(len({round(seconds, 3) for seconds in fresh_until}), 20)

    async def test_invalidating_a_scope_rebuilds_before_answering(self):
        build = Builds()
        await self.copy(build)
        await versioned.invalidate("scope")
        copy = await self.copy(build)
        self.assertEqual((copy.value["value"], copy.refreshing, build.runs), ("v2", False, 2))

    async def test_a_failed_refresh_keeps_serving_the_old_copy_and_rests_before_trying_again(self):
        build = Builds()
        await self.copy(build)
        self.clock.now += FRESH * 1.2
        build.fail = True
        with self.assertLogs(refreshing.logger, logging.ERROR):
            self.assertEqual((await self.copy(build)).value["value"], "v1")
            await self.settle()
        self.assertEqual((await self.copy(build)).value["value"], "v1")
        await self.settle()
        self.assertEqual(build.runs, 2)  # resting: the second old answer started no build
        await asyncio.sleep(0.4)  # the rest is over
        build.fail = False
        await self.copy(build)
        await self.settle()
        self.assertEqual(((await self.copy(build)).value["value"], build.runs), ("v3", 3))


class LineTests(CacheTestCase):
    async def test_no_more_than_two_clinic_builds_run_at_once(self):
        build = Builds()
        build.gate = asyncio.Event()
        clinics = [asyncio.create_task(self.copy(build, key=f"clinic-{n}", scope=f"clinic-{n}")) for n in range(6)]
        await asyncio.sleep(0.05)
        self.assertEqual(build.running, 2)
        build.gate.set()
        await asyncio.gather(*clinics)
        self.assertEqual((build.runs, build.most_at_once), (6, 2))

    async def test_a_busy_group_never_holds_up_a_clinic(self):
        group = Builds("group")
        group.gate = asyncio.Event()
        slow = [asyncio.create_task(self.copy(group, key=f"dso-{n}", scope=f"dso-{n}", line="group")) for n in range(2)]
        await asyncio.sleep(0.05)
        self.assertEqual(group.running, 1)  # the second group build waits in its own line
        clinic = await asyncio.wait_for(self.copy(Builds("clinic")), 1)
        self.assertEqual(clinic.value["value"], "clinic1")
        group.gate.set()
        await asyncio.gather(*slow)


class RedisDownTests(CacheTestCase):
    def setUp(self):
        super().setUp()
        for target in (versioned, refreshing):
            patcher = patch.object(target, "cache_redis", RedisDown())
            patcher.start()
            self.addCleanup(patcher.stop)
        refreshing.forget_memory()

    async def test_each_server_builds_once_and_keeps_its_own_copy(self):
        build = Builds()
        build.gate = asyncio.Event()
        people = [asyncio.create_task(self.copy(build)) for _ in range(10)]
        await asyncio.sleep(0.05)
        build.gate.set()
        await asyncio.gather(*people)
        await self.copy(build)
        self.assertEqual(build.runs, 1)
        # Kept in memory while fresh only: nothing tells this server about changes meanwhile.
        self.clock.now += FRESH * 1.2
        copy = await self.copy(build)
        self.assertEqual((copy.value["value"], copy.refreshing, build.runs), ("v2", False, 2))


class ReportTests(CacheTestCase):
    async def test_what_the_cache_served_is_counted_and_reported(self):
        build = Builds()
        await self.copy(build)                      # waited for a build
        await self.copy(build)                      # fresh
        self.clock.now += FRESH * 1.2
        await self.copy(build)                      # old, refreshed behind the scenes
        await self.settle()
        counts = refreshing.STATS.counts
        self.assertEqual((counts["fresh"], counts["old"], counts["waited"], counts["built"], counts["refreshed"]),
                         (1, 1, 1, 1, 1))
        with self.assertLogs(refreshing.logger, logging.INFO) as logs:
            refreshing.STATS.report(force=True)
        self.assertIn("3 answers, 67% from a copy", logs.output[0])
        self.assertEqual(refreshing.STATS.counts["fresh"], 0)  # counted again from now


# --------------------------------------------------------------------------- the Overview's pages

NOW = datetime.now(timezone.utc)


@unittest.skipIf(FakeAsyncRedis is None, 'needs pip install "fakeredis[lua]"')
class OverviewCacheTests(CacheTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        sessions = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        one_at_a_time = asyncio.Lock()  # one SQLite connection: builds take turns in tests

        @asynccontextmanager
        async def own_session():
            async with one_at_a_time, sessions() as db:
                yield db
        patcher = patch.object(dashboard, "_own_session", own_session)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = Users(id=uuid4(), full_name="owner", email="owner@example.com", password="unused")
        self.dso = Dso(id=uuid4(), name="Bright Smiles", user_id=self.user.id)
        self.north = self.clinic("Northside", 1)
        self.west = self.clinic("Westside", 2)
        patient = Patients(id=uuid4(), clinic_id=self.north.id, FName=encrypt_secret("Secret"),
                           LName=encrypt_secret("Patientname"), Gender=encrypt_secret("Unknown"),
                           phone=encrypt_secret("+15559999"), contact_id=encrypt_secret("c"),
                           contact_id_hash=hash_lookup("c"))
        start = (NOW - timedelta(days=1)).replace(tzinfo=None, hour=9, minute=0, second=0, microsecond=0)
        visit = Appointments(id=uuid4(), clinic_id=self.north.id, pat_id=patient.id, event_id="e", status="Complete",
                             start_time=start.strftime("%Y-%m-%d %H:%M:%S"),
                             end_time=(start + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                             date=start.date().isoformat(), calendar_id="c", booked_by="crm",
                             booked_at=NOW - timedelta(days=3), status_changed_at=NOW - timedelta(days=1))
        self.db.add_all([self.user, self.dso, self.north, self.west, patient, visit])
        await self.db.commit()
        self.parts = {name: 0 for name in ("clinic_numbers_part", "clinic_calls_part", "dso_numbers_part",
                                           "dso_clinic_states_part")}
        for name in self.parts:
            patcher = patch.object(dashboard, name, self.counted(name, getattr(dashboard, name)))
            patcher.start()
            self.addCleanup(patcher.stop)

    def clinic(self, name, number):
        return RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=number,
                                 clinic_timezone="UTC", integrations=connections(webhook_secret="secret"),
                                 owner_id=self.user.id, dso_id=self.dso.id,
                                 operatory_calendar_map={"Scheduled": [{"calendar_id": "c", "operatories": [1]}]})

    def counted(self, name, part):
        async def run(*args, **kwargs):
            self.parts[name] += 1
            return await part(*args, **kwargs)
        return run

    async def clinic_page(self, days=30):
        return await dashboard.build_clinic_dashboard_cached(self.db, self.north, days=days)

    async def group_page(self, days=30):
        return await dashboard.build_dso_dashboard_cached(self.db, self.dso.id, days=days)

    async def test_the_numbers_are_worked_out_off_the_request_loop(self):
        threads = []
        original = dashboard.clinic_numbers

        def numbers(*args, **kwargs):
            threads.append(threading.current_thread())
            return original(*args, **kwargs)
        with patch.object(dashboard, "clinic_numbers", numbers):
            await self.clinic_page()
            await self.group_page(days=7)
        self.assertEqual(len(threads), 3)  # the clinic, then each of the group's two
        self.assertNotIn(threading.main_thread(), threads)

    async def test_every_range_shares_one_call_list(self):
        for days in (7, 30, 90, 365):
            page = await self.clinic_page(days)
            self.assertEqual(page["days"], days)
        self.assertEqual((self.parts["clinic_numbers_part"], self.parts["clinic_calls_part"]), (4, 1))

    async def test_switching_a_clinic_off_shows_at_once_without_rebuilding_the_numbers(self):
        before = await self.group_page()
        self.assertEqual([c["status"] for c in before["clinics"]], ["active", "active"])
        self.north.is_disabled = True
        await self.db.commit()
        await invalidate_dso_clinic_list_cache(dso_id=self.dso.id)  # what switching off does
        for _ in range(3):  # and what each accepted webhook does
            await invalidate_dso_clinic_list_cache(dso_id=self.dso.id)
            after = await self.group_page()
        self.assertEqual([c["status"] for c in after["clinics"]], ["disabled", "active"])
        self.assertEqual(self.parts["dso_numbers_part"], 1)

    async def test_a_renamed_clinic_is_rebuilt_on_both_pages(self):
        await self.clinic_page()
        await self.group_page()
        self.north.clinic_name = "Northside Dental"
        await self.db.commit()
        await clinic_settings._pages_changed(self.north, shown_everywhere=True)
        self.assertEqual((await self.clinic_page())["clinic_name"], "Northside Dental")
        self.assertEqual([c["clinic_name"] for c in (await self.group_page())["clinics"]],
                         ["Northside Dental", "Westside"])
        self.assertEqual((self.parts["clinic_numbers_part"], self.parts["dso_numbers_part"]), (2, 2))

    async def test_a_new_clinic_is_rebuilt_on_the_group_page(self):
        await self.group_page()
        await dashboard_cache.invalidate_dashboards(dso_id=self.dso.id)  # registration does this
        await self.group_page()
        self.assertEqual(self.parts["dso_numbers_part"], 2)

    async def test_copies_from_older_code_are_never_read(self):
        with patch.object(dashboard, "SHAPE", "shape-before-the-deploy"):
            await self.clinic_page()
        await self.clinic_page()
        self.assertEqual(self.parts["clinic_numbers_part"], 2)
        self.assertNotEqual(dashboard.SHAPE, dashboard.shape_of(dashboard.NUMBERS_VERSION + 1))

    async def test_the_page_says_when_its_numbers_were_read_and_whether_newer_ones_are_coming(self):
        first = await self.clinic_page()
        self.assertEqual(datetime.fromisoformat(first["updated_at"]).timestamp(), self.clock.now)
        self.assertFalse(first["refreshing"])
        self.clock.now += 70  # the call list (60 s) is old; the 30-day numbers (120 s) are not
        later = await self.clinic_page()
        self.assertTrue(later["refreshing"])
        self.assertEqual(datetime.fromisoformat(later["updated_at"]).timestamp(), self.clock.now - 70)
        await self.settle()
        self.assertEqual(self.parts["clinic_calls_part"], 2)
        # The call list is new now; the numbers are 70 s old: the page gives the older time.
        settled = await self.clinic_page()
        self.assertFalse(settled["refreshing"])
        self.assertEqual(datetime.fromisoformat(settled["updated_at"]).timestamp(), self.clock.now - 70)

    async def test_the_group_page_never_reads_a_patient_row(self):
        seen = []
        from sqlalchemy import event

        def record(conn, cursor, statement, *args):
            seen.append(statement)
        event.listen(self.engine.sync_engine, "before_cursor_execute", record)
        self.addCleanup(event.remove, self.engine.sync_engine, "before_cursor_execute", record)
        page = await self.group_page()
        self.assertTrue(seen)
        self.assertFalse([s for s in seen if "FROM patients" in s])
        for secret in ("Secret", "Patientname", "+15559999", "call_list"):
            self.assertNotIn(secret, json.dumps(page))

    async def test_browsers_and_proxies_never_keep_the_page(self):
        from app.controllers import dashboard as controller
        response = Response()

        async def access(**kwargs):
            return self.north
        with patch.object(controller, "require_clinic_access", access):
            await controller.get_clinic_dashboard(self.north.id, response, 30, SimpleNamespace(id=uuid4()), self.db)
        self.assertEqual(response.headers["cache-control"], "private, no-store")


if __name__ == "__main__":
    unittest.main()
