"""The dashboards under load: versioned caches rebuilt once at a time, the DSO clinic list
built for its page only, and the sync-log totals in one query.

In-memory SQLite and an in-memory stand-in for Redis; no PostgreSQL, Redis or provider access.
"""
import asyncio
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from runtime_support import configure_test_environment, frozen_clock, guarded_local_services
configure_test_environment()

from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event

from local_database import close_local_session, local_session
from app.infrastructure.cache import dso_clinic_page_cache, sync_log_cache, versioned
from app.models.entities import (AppointmentSyncLog, Dso, RegisteredClinics, RoleAssignment, RoleType, ScopeType,
                                 SyncAlert, SyncDirection, SyncStatus, Users)
from app.security.encryption import encrypt_secret
from app.services import clinic_time, dso_clinic_page_service as clinic_list
from app.services.clinic_health import KEYS_REJECTED, OPENDENTAL_UNREACHABLE
from app.services.sync_log_service import build_clinic_level_summary, build_dso_summary
from clinic_rows import connections

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


# The dashboards' clock is frozen at midday, so "a few minutes ago" is always today.
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def now() -> datetime:
    return NOW


class FakeRedis:
    """The async Redis calls the cache makes. No SCAN on purpose: invalidating must not need it."""

    def __init__(self):
        self.values = {}
        self.down = False
        self.calls = 0
        self.after_read = None  # runs after each command that reads a key: what happens "meanwhile"

    def _check(self):
        self.calls += 1
        if self.down:
            raise RedisConnectionError("Redis is down")

    async def get(self, key):
        self._check()
        value = self.values.get(key)
        self._meanwhile(key)
        return value

    async def eval(self, script, numkeys, key, token):
        # The one script the cache runs, done the way Redis runs a script: as one step.
        self._check()
        assert script == versioned.RELEASE_IF_OURS and numkeys == 1
        released = int(self.values.get(key) == token)
        if released:
            del self.values[key]
        self._meanwhile(key)
        return released

    def _meanwhile(self, key):
        if self.after_read:
            self.after_read(key)

    async def set(self, key, value, *, nx=False, ex=None):
        self._check()
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def setex(self, key, ttl, value):
        self._check()
        self.values[key] = value

    async def incr(self, key):
        self._check()
        self.values[key] = str(int(self.values.get(key, "0")) + 1)
        return int(self.values[key])

    async def exists(self, key):
        self._check()
        return int(key in self.values)

    async def delete(self, key):
        self._check()
        self.values.pop(key, None)

    def pipeline(self, transaction=False):
        return FakePipeline(self)


class FakePipeline:
    """Commands sent together: one round trip (one call), each answered on its own."""

    def __init__(self, redis):
        self.redis, self.keys = redis, []

    def incr(self, key):
        self.keys.append(key)

    async def execute(self, raise_on_error=True):
        self.redis._check()
        for key in self.keys:
            self.redis.values[key] = str(int(self.redis.values.get(key, "0")) + 1)
        return [int(self.redis.values[key]) for key in self.keys]


class Builds:
    """A build function that counts its runs; `gate` holds a run until the test opens it."""

    def __init__(self, value="fresh", *, fail_first=False):
        self.runs = 0
        self.value = value
        self.fail_first = fail_first
        self.gate = None

    async def __call__(self):
        self.runs += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_first and self.runs == 1:
            raise RuntimeError("the database went away")
        return {"value": self.value, "run": self.runs}


class BillingAndTeamPagesTests(unittest.IsolatedAsyncioTestCase):
    """Codex review #5, 2026-12-09: these pages cached with a plain read and write, so a page built
    before a change (a wallet created, a member added) was put back after its invalidation and
    shown for five minutes. They are versioned now, like the dashboards above."""

    def setUp(self):
        self.redis = FakeRedis()
        patcher = patch.object(versioned, "cache_redis", self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def raced(self, read, builder_path, invalidate, before, after):
        """Codex's case: a page starts building, the change is saved and invalidated meanwhile,
        then the slow build finishes. The next read must show the change."""
        values = iter([before, after])
        gate = asyncio.Event()

        async def build(*_args, **_kwargs):
            value = next(values)
            if value is before:
                await gate.wait()
            return SimpleNamespace(model_dump=lambda mode: value)
        with patch(builder_path, build):
            slow = asyncio.create_task(read())
            await asyncio.sleep(0.01)
            await invalidate()
            gate.set()
            await slow
            return await read()

    async def test_a_team_page_built_before_a_member_joined_is_not_shown_after(self):
        from app.infrastructure.cache import team_member_cache
        from app.services import team_member_service
        clinic, dso = uuid4(), uuid4()
        two = {"generated_at": NOW.isoformat(), "active_count": 2, "items": []}
        three = {**two, "active_count": 3}
        page = await self.raced(lambda: team_member_service.build_clinic_team_members_cached(None, clinic_id=clinic),
                                "app.services.team_member_service._build_team_members",
                                lambda: team_member_cache.invalidate_clinic_team_members_cache(clinic_id=clinic),
                                two, three)
        self.assertEqual(page.active_count, 3)
        page = await self.raced(lambda: team_member_service.build_dso_team_members_cached(None, dso_id=dso),
                                "app.services.team_member_service._build_team_members",
                                lambda: team_member_cache.invalidate_dso_team_members_cache(dso_id=dso),
                                two, three)
        self.assertEqual(page.active_count, 3)

    async def test_a_billing_page_built_before_a_wallet_was_made_is_not_shown_after(self):
        from app.infrastructure.cache import toroforge_billing_cache
        from app.services import billing_service
        clinic, dso = uuid4(), uuid4()
        with patch.object(billing_service, "toroforge_clinic_billing_out", lambda **page: page), \
                patch.object(billing_service, "toroforge_dso_billing_out", lambda **page: page):
            page = await self.raced(
                lambda: billing_service.build_clinic_billing_command_center_cached(None, clinic_id=clinic),
                "app.services.billing_service._build_clinic_billing_command_center",
                lambda: toroforge_billing_cache.invalidate_billing_scope(clinic_id=clinic, dso_id=dso),
                {"has_wallet": False}, {"has_wallet": True})
            self.assertTrue(page["has_wallet"])
            page = await self.raced(
                lambda: billing_service.build_dso_billing_command_center_cached(None, dso_id=dso),
                "app.services.billing_service._build_dso_billing_command_center",
                lambda: toroforge_billing_cache.invalidate_billing_scope(clinic_id=None, dso_id=dso),
                {"has_wallet": False}, {"has_wallet": True})
            self.assertTrue(page["has_wallet"])

    async def test_each_billing_page_is_rebuilt_by_its_own_invalidation(self):
        # The wallet and transfer services invalidate one page at a time.
        from app.infrastructure.cache import toroforge_billing_cache
        from app.services import billing_service
        clinic, dso = uuid4(), uuid4()
        with patch.object(billing_service, "toroforge_clinic_billing_out", lambda **page: page), \
                patch.object(billing_service, "toroforge_dso_billing_out", lambda **page: page):
            page = await self.raced(
                lambda: billing_service.build_clinic_billing_command_center_cached(None, clinic_id=clinic),
                "app.services.billing_service._build_clinic_billing_command_center",
                lambda: toroforge_billing_cache.invalidate_clinic_billing_cache(clinic_id=clinic),
                {"has_wallet": False}, {"has_wallet": True})
            self.assertTrue(page["has_wallet"])
            page = await self.raced(
                lambda: billing_service.build_dso_billing_command_center_cached(None, dso_id=dso),
                "app.services.billing_service._build_dso_billing_command_center",
                lambda: toroforge_billing_cache.invalidate_dso_billing_cache(dso_id=dso),
                {"has_wallet": False}, {"has_wallet": True})
            self.assertTrue(page["has_wallet"])

    async def test_a_clinics_change_reaches_its_dsos_billing_page_and_no_other(self):
        from app.infrastructure.cache import toroforge_billing_cache
        clinic, dso, other = uuid4(), uuid4(), uuid4()
        await toroforge_billing_cache.invalidate_billing_scope(clinic_id=clinic, dso_id=dso)
        self.assertEqual(set(self.redis.values), {f"cache_version:billing:clinic:{clinic}",
                                                  f"cache_version:billing:dso:{dso}"})
        self.assertNotIn(f"cache_version:billing:dso:{other}", self.redis.values)


class VersionedCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        patcher = patch.object(versioned, "cache_redis", self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_cached_entry_is_built_once_and_then_read(self):
        build = Builds()
        first = await versioned.cached("scope", "page", 60, build)
        second = await versioned.cached("scope", "page", 60, build)
        self.assertEqual((first, second, build.runs), ({"value": "fresh", "run": 1},) * 2 + (1,))

    async def test_invalidating_a_clinic_rebuilds_its_pages_and_its_dsos_only(self):
        clinic, dso, other = uuid4(), uuid4(), uuid4()
        scopes = {name: sync_log_cache.sync_log_scope(kind, id_)
                  for name, kind, id_ in (("clinic", "clinic", clinic), ("dso", "dso", dso), ("other", "clinic", other))}
        builds = {name: Builds() for name in scopes}
        for name, scope in scopes.items():
            await versioned.cached(scope, f"page:{name}", 60, builds[name])

        await sync_log_cache.invalidate_hot_sync_log_cache(dso_id=dso, clinic_id=clinic)

        for name, scope in scopes.items():
            await versioned.cached(scope, f"page:{name}", 60, builds[name])
        self.assertEqual({name: build.runs for name, build in builds.items()}, {"clinic": 2, "dso": 2, "other": 1})

    async def test_invalidating_is_one_counter_per_scope_whatever_is_cached(self):
        dso = uuid4()
        for page in range(50):
            await versioned.cached(dso_clinic_page_cache.dso_clinic_list_scope(dso), f"page:{page}", 60, Builds())
        before = dict(self.redis.values)
        await dso_clinic_page_cache.invalidate_dso_clinic_list_cache(dso_id=dso)
        changed = {key for key in self.redis.values if before.get(key) != self.redis.values[key]}
        self.assertEqual(changed, {f"cache_version:dso_clinics:dso:{dso}"})

    async def test_requests_that_miss_together_share_one_build(self):
        build = Builds()
        build.gate = asyncio.Event()
        callers = [asyncio.create_task(versioned.cached("scope", "page", 60, build)) for _ in range(5)]
        await asyncio.sleep(0.01)  # all five have missed; the first is building
        build.gate.set()
        results = await asyncio.gather(*callers)
        self.assertEqual(build.runs, 1)
        self.assertEqual(results, [{"value": "fresh", "run": 1}] * 5)
        self.assertNotIn("page:v0:building", self.redis.values)  # the lock is gone

    async def test_a_build_that_started_before_a_change_is_never_read_after_it(self):
        build = Builds("before the change")
        build.gate = asyncio.Event()
        slow = asyncio.create_task(versioned.cached("scope", "page", 60, build))
        await asyncio.sleep(0.01)
        await versioned.invalidate("scope")  # a sync log changed while the page was being built
        build.gate.set()
        await slow
        build.value = "after the change"
        self.assertEqual((await versioned.cached("scope", "page", 60, build))["value"], "after the change")

    async def test_when_the_builder_fails_the_waiting_request_builds_it_itself(self):
        build = Builds(fail_first=True)
        build.gate = asyncio.Event()
        failing = asyncio.create_task(versioned.cached("scope", "page", 60, build))
        await asyncio.sleep(0.01)
        waiting = asyncio.create_task(versioned.cached("scope", "page", 60, build))
        await asyncio.sleep(0.01)
        build.gate.set()
        with self.assertRaises(RuntimeError):
            await failing
        # It sees the lock go and builds at once, rather than waiting out WAIT_FOR_BUILD.
        with patch.object(versioned, "WAIT_FOR_BUILD", 30):
            self.assertEqual(await asyncio.wait_for(waiting, 1), {"value": "fresh", "run": 2})

    async def test_a_stuck_build_only_costs_the_others_a_short_wait(self):
        self.redis.values["page:v0:building"] = "someone else's lock"  # its builder never finishes
        build = Builds()
        with patch.object(versioned, "WAIT_FOR_BUILD", 0.2):
            self.assertEqual(await versioned.cached("scope", "page", 60, build), {"value": "fresh", "run": 1})
        self.assertEqual(self.redis.values["page:v0:building"], "someone else's lock")  # theirs is left alone

    async def test_without_redis_every_request_builds_and_nothing_fails(self):
        self.redis.down = True
        build = Builds()
        with self.assertLogs("app.infrastructure.cache.resilience", level="WARNING"):
            await versioned.cached("scope", "page", 60, build)
            await versioned.cached("scope", "page", 60, build)
            await versioned.invalidate("scope")
        self.assertEqual(build.runs, 2)
        # One try each: every failed call can cost the app's 2-second Redis timeout.
        self.assertEqual(self.redis.calls, 3)

    async def test_a_lock_taken_just_as_ours_expires_is_not_deleted(self):
        # The race Codex reproduced: our lock expires right after we look at it and the next
        # builder takes it. Look-then-delete as two commands deleted theirs.
        lock = "page:v0:building"

        def ours_expires_and_the_next_builder_takes_it(key):
            if key == lock:
                self.redis.values[lock] = "the next builder's lock"
        self.redis.after_read = ours_expires_and_the_next_builder_takes_it
        await versioned.cached("scope", "page", 60, Builds())
        self.assertEqual(self.redis.values[lock], "the next builder's lock")

    async def test_a_build_that_outlived_its_lock_leaves_the_next_builders_lock_alone(self):
        async def slow_build():
            # Ours expired meanwhile and another request took the lock.
            self.redis.values["page:v0:building"] = "the next builder's lock"
            return {"value": "fresh"}
        await versioned.cached("scope", "page", 60, slow_build)
        self.assertEqual(self.redis.values["page:v0:building"], "the next builder's lock")


class PageTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db, self.engine = await local_session()
        self.addAsyncCleanup(close_local_session, self.db, self.engine)
        # Every clock the pages read: each clinic's "today", and the clinic list's "now".
        for module in (clinic_time, clinic_list):
            patcher = patch.object(module, "datetime", frozen_clock(NOW))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = Users(id=uuid4(), full_name="owner", email="owner@example.com", password="unused")
        self.dso = Dso(id=uuid4(), name="Coast to Coast", user_id=self.user.id)
        self.db.add_all([self.user, self.dso])
        await self.db.commit()

    def clinic(self, name, number, **fields):
        clinic = RegisteredClinics(id=uuid4(), crm_type="ghl", clinic_name=name, clinic_number=number,
                                   clinic_timezone="UTC", integrations=connections(webhook_secret="secret"),
                                   owner_id=self.user.id, dso_id=self.dso.id,
                                   operatory_calendar_map={"Scheduled": [{"calendar_id": "c", "operatories": [1]}]})
        for field, value in fields.items():
            setattr(clinic, field, value)
        self.db.add(clinic)
        return clinic

    def log(self, clinic, status, at):
        self.db.add(AppointmentSyncLog(id=uuid4(), clinic_id=clinic.id, direction=SyncDirection.CRM_TO_OD,
                                       appointment_status="Scheduled", sync_status=status,
                                       change_key=str(uuid4()), started_at=at))

    def count_queries(self, table):
        """How many statements read `table` while the block runs."""
        seen = []

        def record(conn, cursor, statement, *args):
            if f"FROM {table}" in statement:
                seen.append(statement)
        event.listen(self.engine.sync_engine, "before_cursor_execute", record)
        self.addCleanup(event.remove, self.engine.sync_engine, "before_cursor_execute", record)
        return seen


class SummaryTotalsTests(PageTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sunrise = self.clinic("Sunrise", 1)
        self.harbor = self.clinic("Harbor", 2)
        today = now() - timedelta(minutes=5)
        for status, count in ((SyncStatus.PROCESSED, 4), (SyncStatus.QUEUED, 1), (SyncStatus.PROCESSING, 2),
                              (SyncStatus.RETRYING, 3), (SyncStatus.FAILED, 5)):
            for _ in range(count):
                self.log(self.sunrise, status, today)
        self.log(self.harbor, SyncStatus.FAILED, today)
        self.log(self.sunrise, SyncStatus.PROCESSED, now() - timedelta(days=3))  # another day
        await self.db.commit()

    async def test_each_total_counts_its_own_statuses_in_one_query(self):
        queries = self.count_queries("appointment_sync_logs")
        summary = await build_clinic_level_summary(self.db, self.sunrise.id, None, None)
        self.assertEqual((summary.synced_today, summary.in_progress, summary.needs_attention, summary.failed),
                         (4, 3, 3, 5))
        self.assertEqual(len(queries), 1)

    async def test_the_dso_totals_cover_its_clinics_or_the_one_picked(self):
        everything = await build_dso_summary(self.db, self.dso.id, None, None, None)
        harbor = await build_dso_summary(self.db, self.dso.id, self.harbor.id, None, None)
        self.assertEqual(everything.failed, 6)
        self.assertEqual((harbor.synced_today, harbor.failed), (0, 1))

    async def test_another_dsos_logs_are_not_counted(self):
        summary = await build_dso_summary(self.db, uuid4(), None, None, None)
        self.assertEqual((summary.synced_today, summary.in_progress, summary.needs_attention, summary.failed),
                         (0, 0, 0, 0))


async def no_cache(scope, key, ttl_seconds, build):
    return await build()


class ClinicListTests(PageTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        patcher = patch.object(clinic_list, "cached", no_cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        long_ago = now() - timedelta(hours=3)
        # Alphabetical: the page order.
        self.apex = self.clinic("Apex", 1)
        self.bay = self.clinic("Bay", 2, od_health_status=KEYS_REJECTED, od_health_reason="Update the keys")
        self.cove = self.clinic("Cove", 3, is_disabled=True, disabled_at=long_ago)
        self.dune = self.clinic("Dune", 4, od_health_status=OPENDENTAL_UNREACHABLE, od_health_changed_at=long_ago)
        self.elm = self.clinic("Elm", 5)
        self.elm.connection("practice").credentials = {  # will not decrypt: incomplete
            **self.elm.connection("practice").credentials, "customer_key": "typed in by hand"}
        self.fern = self.clinic("Fern", 6)
        self.db.add(SyncAlert(id=uuid4(), clinic_id=self.fern.id, audience="clinic", code="chair_mapping",
                              subject_key="", message="Map the chair", created_at=long_ago, last_seen_at=long_ago))
        for clinic, synced in ((self.apex, 2), (self.dune, 1), (self.fern, 3)):
            for _ in range(synced):
                self.log(clinic, SyncStatus.PROCESSED, now() - timedelta(minutes=10))
        self.log(self.apex, SyncStatus.FAILED, now() - timedelta(minutes=1))  # its latest sync, not a success
        self.log(self.bay, SyncStatus.PROCESSED, now() - timedelta(days=40))  # long before today
        self.db.add(RoleAssignment(id=uuid4(), user_id=self.user.id, scope_type=ScopeType.CLINIC,
                                   role=RoleType.MANAGER, clinic_id=self.bay.id, is_active=True))
        await self.db.commit()

    async def page(self, *, limit=2, offset=0, status_filter=None, search=None):
        return await clinic_list.build_dso_clinic_list(self.db, dso_id=self.dso.id, user_id=self.user.id,
                                                       search=search, status_filter=status_filter,
                                                       limit=limit, offset=offset)

    async def test_the_summary_counts_every_matching_clinic_not_just_the_page(self):
        first = await self.page(limit=2, offset=0)
        self.assertEqual([row.clinic_name for row in first.items], ["Apex", "Bay"])
        self.assertEqual(first.visible_count, 2)
        summary = first.summary
        self.assertEqual((summary.total_clinics, summary.active_clinics, summary.disabled_clinics,
                          summary.needs_attention, summary.synced_today), (6, 5, 1, 4, 6))
        later = await self.page(limit=2, offset=4)
        self.assertEqual([row.clinic_name for row in later.items], ["Elm", "Fern"])
        self.assertEqual(later.summary, summary)

    async def test_each_row_says_what_needs_attention(self):
        rows = {row.clinic_name: row for row in (await self.page(limit=10)).items}
        self.assertEqual({name: row.attention_reason for name, row in rows.items()}, {
            "Apex": None, "Bay": "Update the keys", "Cove": None,
            "Dune": rows["Dune"].attention_reason, "Elm": "Clinic settings are incomplete", "Fern": "Map the chair"})
        self.assertTrue(rows["Dune"].attention_reason.startswith("OpenDental has not answered since"))
        self.assertEqual({name for name, row in rows.items() if row.needs_attention}, {"Bay", "Dune", "Elm", "Fern"})

    async def test_rows_carry_todays_syncs_the_latest_sync_and_the_users_actions(self):
        rows = {row.clinic_name: row for row in (await self.page(limit=10)).items}
        self.assertEqual({name: row.synced_today for name, row in rows.items()},
                         {"Apex": 2, "Bay": 0, "Cove": 0, "Dune": 1, "Elm": 0, "Fern": 3})
        latest = rows["Apex"].last_sync_at.replace(tzinfo=timezone.utc)
        self.assertLess(now() - latest, timedelta(minutes=2))  # the failed one, a minute ago
        self.assertEqual(rows["Bay"].last_sync_at.replace(tzinfo=timezone.utc).date(),
                         (now() - timedelta(days=40)).date())
        self.assertIsNone(rows["Elm"].last_sync_at)
        self.assertTrue(rows["Bay"].actions.can_edit)
        self.assertFalse(rows["Apex"].actions.can_view)

    async def test_the_status_filter_narrows_the_counts_but_not_the_total(self):
        disabled = await self.page(limit=10, status_filter="disabled")
        self.assertEqual([row.clinic_name for row in disabled.items], ["Cove"])
        self.assertEqual((disabled.summary.total_clinics, disabled.summary.active_clinics,
                          disabled.summary.disabled_clinics, disabled.summary.needs_attention), (6, 0, 1, 0))

    async def test_only_the_page_gets_its_latest_sync_and_roles_read(self):
        read = {}

        def spy(name):
            original = getattr(clinic_list, name)

            async def wrapper(db, *args):
                read[name] = set(args[-1])
                return await original(db, *args)
            return patch.object(clinic_list, name, wrapper)

        with spy("_last_sync_at"), spy("_clinic_roles"):
            await self.page(limit=2, offset=2)
        self.assertEqual(read, {"_last_sync_at": {self.cove.id, self.dune.id},
                                "_clinic_roles": {self.cove.id, self.dune.id}})

    async def test_clinics_with_the_same_name_keep_their_place_between_pages(self):
        # Saved larger id first, so only ordering by id (not by when they were saved) passes.
        later, earlier = (self.clinic("Twin", number, id=UUID(f"aaaaaaaa-0000-0000-0000-00000000000{last}"))
                          for number, last in ((7, 2), (8, 1)))
        await self.db.commit()
        pages = [await self.page(limit=1, offset=offset, search="Twin") for offset in (0, 1)]
        self.assertEqual([page.items[0].id for page in pages], [earlier.id, later.id])


if __name__ == "__main__":
    unittest.main()
