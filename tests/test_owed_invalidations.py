"""A change the cache server was not told of (review, 2026-12-17): app/infrastructure/
owed_invalidations.py and cache/versioned.py.

Invalidating a cache runs after the change is saved. While the cache server could not be reached
its numbers stayed as they were, and once it answered again, holding what it held before, a page
built before the change was shown as current until its own time ran out. What it could not be
told is now noted on the ops server and told by whoever next reads or drops a cache; all the
scopes of one change go in one round trip, with one short wait at most.

Both servers are fakeredis, running the Lua as Redis would. "Another process" is played by
versioned.forget_owed(): a process knows only what it noted or found noted itself.
"""
import asyncio
import time
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from redis.exceptions import ConnectionError as RedisConnectionError

from runtime_support import configure_test_environment
configure_test_environment()

from app.infrastructure import owed_invalidations
from app.infrastructure.cache import refreshing, versioned
from app.services import sync_log_events

try:
    from fakeredis import FakeAsyncRedis
    import lupa  # noqa: F401  (fakeredis runs Lua scripts with it)
except ImportError:
    FakeAsyncRedis = None

SCOPE = "sync_logs:clinic:harbour"
OWED = owed_invalidations.OWED


class Server:
    """A Redis server that can be put out of reach, made to refuse some commands, or to hang;
    `asked` counts what it was asked (a pipeline is one question: one round trip)."""

    def __init__(self):
        self.redis = FakeAsyncRedis(decode_responses=True)
        self.down = False
        self.refuses = set()   # commands that fail while the rest go through
        self.hangs = False
        self.asked = Counter()
        self.meanwhile = None   # (command, coroutine function): runs as that command arrives
        self.afterwards = None  # (command, coroutine function): runs once it is answered, before the answer is back

    async def _reach(self, name):
        self.asked[name] += 1
        if self.hangs:
            await asyncio.sleep(3600)
        if self.down or name in self.refuses:
            raise RedisConnectionError("out of reach")
        if self.meanwhile and self.meanwhile[0] == name:
            await self.meanwhile[1]()

    def pipeline(self, transaction=False):
        pipe, server = self.redis.pipeline(transaction=transaction), self

        class Sent:
            def __getattr__(self, name):
                return getattr(pipe, name)

            async def execute(self, raise_on_error=True):
                await server._reach("pipeline")
                return await pipe.execute(raise_on_error=raise_on_error)
        return Sent()

    def __getattr__(self, name):
        command = getattr(self.redis, name)

        async def ask(*args, **kwargs):
            await self._reach(name)
            answer = await command(*args, **kwargs)
            if self.afterwards and self.afterwards[0] == name:
                await self.afterwards[1]()
            return answer
        return ask


class Page:
    """A page built from the database: how many appointments it shows, and how often it was built."""

    def __init__(self, appointments):
        self.appointments, self.builds = appointments, 0

    async def __call__(self):
        self.builds += 1
        return {"appointments": self.appointments}


@unittest.skipIf(FakeAsyncRedis is None, 'needs pip install "fakeredis[lua]"')
class OwedTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cache, self.ops = Server(), Server()
        for target, name, value in ((versioned, "cache_redis", self.cache), (refreshing, "cache_redis", self.cache),
                                    (owed_invalidations, "LEDGER", self.ops)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        versioned.forget_owed()
        self.addCleanup(versioned.forget_owed)
        self.page = Page(50)

    async def shown(self, scope=SCOPE):
        return (await versioned.cached(scope, f"page:{scope}", 600, self.page))["appointments"]

    async def noted(self):
        """The scopes the ops server holds as owed (each under the generation of its last note)."""
        return set(await self.ops.redis.hgetall(OWED))

    async def number(self, scope=SCOPE):
        return await self.cache.redis.get(f"cache_version:{scope}")

    another_process = staticmethod(versioned.forget_owed)

    async def saved_while_out_of_reach(self, *scopes):
        """Five more appointments are saved while the cache server cannot be reached; it then
        answers again, holding what it held before."""
        self.assertEqual(await self.shown(), 50)
        self.cache.down = True
        self.page.appointments = 55
        with self.assertLogs(versioned.logger, "WARNING"):
            await versioned.invalidate(*(scopes or (SCOPE,)))
        self.cache.down = False


class StalePageTests(OwedTestCase):
    async def test_a_change_saved_while_the_cache_server_was_out_of_reach_is_shown_once_it_is_back(self):
        # The review's case: 50 shown, five more saved, the invalidation lost, 50 shown for as long
        # as the page lived.
        await self.saved_while_out_of_reach()
        self.assertEqual(await self.noted(), {SCOPE})  # owed, on the ops server
        self.another_process()  # the web server, which knows nothing of the worker's lost invalidation
        self.assertEqual(await self.shown(), 55)
        self.assertEqual((await self.noted(), await self.number()), (set(), "1"))  # told, and owed no more
        self.assertEqual((await self.shown(), self.page.builds), (55, 2))  # and cached again

    async def test_the_process_that_could_not_tell_it_tells_it_at_its_next_read(self):
        await self.saved_while_out_of_reach()
        self.assertEqual(await self.shown(), 55)
        self.assertEqual((await self.noted(), await self.number()), (set(), "1"))

    async def test_while_it_is_out_of_reach_pages_are_built_and_nothing_is_asked_of_the_ops_server(self):
        self.assertEqual(await self.shown(), 50)
        self.cache.down = True
        self.page.appointments = 55
        self.ops.asked.clear()
        self.another_process()  # even one whose look is due
        with self.assertLogs("app.infrastructure.cache.resilience", "WARNING"):
            self.assertEqual([await self.shown() for _ in range(3)], [55, 55, 55])
        self.assertEqual(sum(self.ops.asked.values()), 0)

    async def test_a_scope_still_owed_is_never_read_from_the_cache(self):
        # The cache server answers reads again, but not yet the invalidation it is owed.
        await self.saved_while_out_of_reach()
        self.cache.refuses = {"pipeline"}
        with self.assertLogs(versioned.logger, "WARNING"):
            self.assertEqual([await self.shown(), await self.shown()], [55, 55])  # built, not the 50 it holds
        self.assertEqual((await self.noted(), await self.number()), ({SCOPE}, None))
        # Another scope, owed nothing, is still read from the cache meanwhile.
        other = Page(7)
        for _ in range(2):
            await versioned.cached("billing:clinic:harbour", "page", 600, other)
        self.assertEqual(other.builds, 1)
        self.cache.refuses = set()
        self.another_process()
        self.assertEqual(await self.shown(), 55)
        self.assertEqual((await self.noted(), await self.number()), (set(), "1"))

    async def test_what_is_owed_not_being_known_keeps_what_the_process_knows(self):
        await self.saved_while_out_of_reach()
        self.ops.down = True  # the ops server cannot be asked what is owed
        with self.assertLogs(owed_invalidations.logger, "WARNING"):
            self.assertEqual(await self.shown(), 55)  # this process noted it: not read from the cache
        self.ops.down = False
        versioned._OWED.look_at = 0.0  # its next look
        self.assertEqual(await self.shown(), 55)
        self.assertEqual((await self.noted(), await self.number()), (set(), "1"))

    async def test_an_invalidation_noted_while_another_is_told_is_still_owed(self):
        await self.saved_while_out_of_reach()

        async def another_is_noted():
            self.cache.meanwhile = None
            await owed_invalidations.note((SCOPE,))
        self.cache.meanwhile = ("pipeline", another_is_noted)  # as the cache server is told of the first
        self.another_process()
        await self.shown()
        self.assertEqual((await self.noted(), await self.number()), ({SCOPE}, "1"))
        self.assertEqual(await self.shown(), 55)  # known still owed here: looked for again at once
        self.assertEqual((await self.noted(), await self.number()), (set(), "2"))

    async def test_the_next_change_tells_what_is_owed_too(self):
        # A worker reads no pages: its next invalidation that goes through settles the earlier ones.
        await self.saved_while_out_of_reach()
        self.another_process()
        await versioned.invalidate("billing:clinic:harbour")
        self.assertEqual((await self.noted(), await self.number()), (set(), "1"))

    async def test_a_process_looks_for_what_is_owed_once_a_second_at_most(self):
        for _ in range(5):
            await self.shown()
        await versioned.invalidate(SCOPE)
        self.assertEqual(self.ops.asked, Counter({"hgetall": 1}))

    async def test_the_overview_goes_by_it_too(self):
        scope, built = "dashboard:clinic:harbour", Page(50)

        async def copy():
            return (await refreshing.copy_of(scope, "overview", fresh_seconds=600, line="clinic", build=built)).value
        self.addCleanup(refreshing.forget_memory)
        self.assertEqual((await copy())["appointments"], 50)
        self.cache.down = True
        built.appointments = 55
        with self.assertLogs(versioned.logger, "WARNING"):
            await versioned.invalidate(scope)  # the clinic's settings were saved
        self.cache.down = False
        self.another_process()
        self.assertEqual((await copy())["appointments"], 55)


class TwoProcessesTellingTests(OwedTestCase):
    """Two processes telling the cache server of the same owed invalidation (review, 2026-12-17).
    What is owed was a count, and each process took one off for what it had told: the first took
    off the one both had read; the second, arriving late, took off one noted since, for a change
    saved during a second outage. Nothing was owed any more, and the page stayed as it was before
    that change. Each note is now a generation of its own, and only the generation read is taken off."""

    async def second_change_while_out_of_reach(self):
        self.cache.down = True
        self.page.appointments = 60
        with self.assertLogs(versioned.logger, "WARNING"):
            await versioned.invalidate(SCOPE)
        self.cache.down = False

    async def test_the_late_one_never_takes_off_a_newer_invalidation(self):
        # The review's run: 50 shown; 55 after the first recovery; 60 saved; 55 shown, nothing owed.
        await self.saved_while_out_of_reach()

        async def the_other_process_finishes_first_and_a_second_outage_follows():
            self.ops.meanwhile = None
            generations = await owed_invalidations.owed()  # server A read the same as server B
            self.assertEqual(await owed_invalidations.told(generations), set())  # ... and took it off
            self.assertEqual(await self.noted(), set())
            await self.second_change_while_out_of_reach()  # five more, the cache server out of reach again
        # Server B has read what is owed and told the cache server; as it goes to take it off:
        self.ops.meanwhile = ("pipeline", the_other_process_finishes_first_and_a_second_outage_follows)
        self.another_process()
        await self.shown()

        self.assertEqual(await self.noted(), {SCOPE})  # the newer one is still owed
        self.another_process()
        self.assertEqual(await self.shown(), 60)  # so the page is built again: not the 55 it held
        self.assertEqual(await self.noted(), set())

    async def test_only_the_generation_read_is_taken_off(self):
        await owed_invalidations.note((SCOPE, "billing:clinic:harbour"))
        first, second = await owed_invalidations.owed(), await owed_invalidations.owed()  # two processes
        self.assertEqual(first, second)
        self.assertEqual(await owed_invalidations.told(first), set())
        self.assertEqual(await self.noted(), set())
        await owed_invalidations.note((SCOPE,))  # noted again: a new generation
        self.assertNotEqual((await owed_invalidations.owed())[SCOPE], first[SCOPE])
        self.assertEqual(await owed_invalidations.told(second), {SCOPE})  # still owed, and said so
        self.assertEqual(await self.noted(), {SCOPE})

    async def test_one_telling_covers_every_note_before_it(self):
        for _ in range(3):  # three changes while it was out of reach: one number to raise
            await owed_invalidations.note((SCOPE,))
        self.assertEqual(await owed_invalidations.told(await owed_invalidations.owed()), set())
        self.assertEqual(await self.noted(), set())

    async def test_both_telling_at_once_owe_nothing_after(self):
        await self.saved_while_out_of_reach()
        first, second = await owed_invalidations.owed(), await owed_invalidations.owed()
        self.assertEqual(await owed_invalidations.told(first), set())
        self.assertEqual(await owed_invalidations.told(second), set())  # already taken off: nothing newer
        self.assertEqual(await self.noted(), set())


class OneLookAtATimeTests(OwedTestCase):
    """Two requests for the same page while the cache server is being told what it is owed (review,
    2026-12-17). A process looks once a second at most; the second request found the look "done
    for this second" while the first was still raising the number, read the old one, and showed 50
    next to the first one's 55. It now waits for the look under way, and reads the number again."""

    async def a_look_held_up(self):
        """A change the cache server is owed, and a process whose look is held at its first step."""
        await self.saved_while_out_of_reach()
        self.another_process()
        held, release = asyncio.Event(), asyncio.Event()

        async def hold():
            self.ops.meanwhile = None
            held.set()
            await release.wait()
        self.ops.meanwhile = ("hgetall", hold)
        first = asyncio.create_task(self.shown())
        await held.wait()
        return first, release

    async def test_a_second_request_waits_for_the_look_and_shows_the_same_page(self):
        first, release = await self.a_look_held_up()
        looks = self.ops.asked["hgetall"]
        second = asyncio.create_task(self.shown())
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertFalse(second.done())  # not read past the look, to the number as it was
        release.set()
        self.assertEqual([await first, await second], [55, 55])
        self.assertEqual(self.ops.asked["hgetall"], looks)  # one look between them

    async def test_a_number_read_as_a_look_began_is_read_again_after_it(self):
        # The second request read the number before it was raised, and the answer reached it after
        # the first one's look was over: no look to wait for, and none due for a second.
        await self.saved_while_out_of_reach()
        self.another_process()

        async def a_whole_look_goes_by():
            self.cache.afterwards = None
            self.assertEqual(await self.shown(), 55)  # the first request: looks, raises, builds
        self.cache.afterwards = ("get", a_whole_look_goes_by)
        self.assertEqual(await self.shown(), 55)  # the second: not the 50 under the number it had read

    async def test_a_saved_change_is_not_kept_waiting_for_a_look_under_way(self):
        first, release = await self.a_look_held_up()
        await asyncio.wait_for(versioned.invalidate("billing:clinic:harbour"), 0.5)
        self.assertEqual(await self.number("billing:clinic:harbour"), "1")
        release.set()
        self.assertEqual(await first, 55)

    async def test_a_look_cut_short_keeps_nobody_waiting_and_is_made_again_at_once(self):
        first, release = await self.a_look_held_up()
        second = asyncio.create_task(self.shown())
        for _ in range(20):
            await asyncio.sleep(0)
        first.cancel()  # its request went away mid-look
        with self.assertRaises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, 1)
        self.assertEqual(await self.shown(), 55)  # the next request looks, and tells it
        self.assertEqual((await self.noted(), await self.number()), (set(), "1"))

    async def test_a_waiting_request_going_away_leaves_the_look_to_finish(self):
        first, release = await self.a_look_held_up()
        second = asyncio.create_task(self.shown())
        for _ in range(20):
            await asyncio.sleep(0)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        release.set()
        self.assertEqual(await first, 55)
        self.assertEqual(await self.noted(), set())

    async def test_a_look_left_by_a_loop_that_is_gone_is_not_waited_for(self):
        # A worker runs each job in a loop of its own, and what this process knows outlives them.
        await self.saved_while_out_of_reach()
        self.another_process()
        gone = asyncio.new_event_loop()
        self.addCleanup(gone.close)
        versioned._OWED.looking = gone.create_future()
        self.assertEqual(await asyncio.wait_for(self.shown(), 1), 55)


class OneRoundTripTests(OwedTestCase):
    async def test_the_scopes_of_one_change_go_together(self):
        scopes = [f"sync_logs:clinic:{uuid4()}", f"sync_logs:dso:{uuid4()}", f"billing:clinic:{uuid4()}"]
        await versioned.invalidate(*scopes, scopes[0])  # one named twice is raised once
        self.assertEqual(self.cache.asked["pipeline"], 1)
        self.assertEqual([await self.number(scope) for scope in scopes], ["1", "1", "1"])

    async def test_the_scopes_noted_on_a_session_go_together(self):
        db = SimpleNamespace(info={})
        versioned.note_changed(db, "audit:clinic:harbour", "team:clinic:harbour")
        versioned.note_changed(db, "audit:dso:coast")
        await versioned.invalidate_noted(db)
        self.assertEqual((self.cache.asked["pipeline"], db.info), (1, {}))

    async def test_a_cache_server_that_does_not_answer_is_waited_for_once_and_briefly(self):
        # One after the other, each scope could wait out Redis's own timeout (2 s to connect, 2 s
        # to answer) while the person whose change was already saved waited.
        self.cache.hangs = True
        scopes = [f"sync_logs:clinic:{uuid4()}", f"sync_logs:dso:{uuid4()}", f"billing:clinic:{uuid4()}"]
        started = time.monotonic()
        with patch.object(versioned, "INVALIDATE_WITHIN", 0.05), self.assertLogs(versioned.logger, "WARNING"):
            await versioned.invalidate(*scopes)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(self.cache.asked["pipeline"], 1)
        self.assertEqual(await self.noted(), set(scopes))  # none of them lost

    async def test_neither_server_answering_is_waited_for_briefly_and_fails_nothing(self):
        self.cache.hangs = self.ops.hangs = True
        started = time.monotonic()
        with patch.object(versioned, "INVALIDATE_WITHIN", 0.05), patch.object(owed_invalidations, "WITHIN", 0.05), \
                self.assertLogs(versioned.logger, "ERROR") as logs:
            await versioned.invalidate(SCOPE)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIn("nor noted as owed", logs.output[-1])

    async def test_one_scope_refused_lets_the_others_through_and_is_owed(self):
        await self.cache.redis.set("cache_version:broken", "not a number")
        with self.assertLogs(versioned.logger, "WARNING"):
            await versioned.invalidate("broken", SCOPE)
        self.assertEqual((await self.number(), await self.noted()), ("1", {"broken"}))

    async def test_with_one_server_for_both_nothing_is_noted_and_nothing_fails(self):
        # REDIS_CACHE_URL empty: the server out of reach is the only one there is.
        self.cache.down = True
        with patch.object(owed_invalidations, "LEDGER", None), self.assertLogs(versioned.logger, "WARNING") as logs:
            await versioned.invalidate(SCOPE)
        self.assertEqual([record.levelname for record in logs.records], ["WARNING"])  # as before: logged
        self.assertEqual(sum(self.ops.asked.values()), 0)
        self.cache.down = False
        with patch.object(owed_invalidations, "LEDGER", None):
            self.assertEqual(await self.shown(), 50)
        self.assertEqual(sum(self.ops.asked.values()), 0)


class LiveUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_cache_server_that_does_not_answer_holds_a_saved_change_up_only_briefly(self):
        async def never(*args):
            await asyncio.sleep(3600)
        clinic = SimpleNamespace(id=uuid4(), dso_id=uuid4())
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(first=lambda: clinic)))
        started = time.monotonic()
        with patch.object(sync_log_events, "cache_redis", SimpleNamespace(publish=never)), \
                patch.object(sync_log_events, "invalidate_hot_sync_log_cache", AsyncMock()), \
                patch.object(sync_log_events, "PUBLISH_WITHIN", 0.05), \
                self.assertLogs(sync_log_events.logger, "ERROR"):
            await sync_log_events.publish_sync_log_changed(db, clinic_id=clinic.id, sync_log_id=uuid4())
        self.assertLess(time.monotonic() - started, 1.0)


if __name__ == "__main__":
    unittest.main()
