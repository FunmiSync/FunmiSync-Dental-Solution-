"""The pace FumiSync keeps with each OpenDental database (app.infrastructure.pacer).

OpenDental takes one request a second per customer key and runs each on the office's own server.
Every FumiSync process shares one pace per database through Redis; live changes go before bulk
work; when OpenDental says to slow down, everyone waits. The same rules are checked twice: in
Redis (fakeredis with Lua, when it is installed: pip install "fakeredis[lua]"), and in one process
alone, which is what FumiSync falls back on while Redis fails.

Real time, in tenths of a second: each rule takes well under a second to show. Only lower bounds
are checked on the clock ("waited at least"), which a busy machine cannot break. "At once" is
checked by counting the times a caller waited and asked again, "gave up its place" by looking at
the line, and who goes first by letting each caller join the line before the next one starts.
"""
import asyncio
import contextvars
import random
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from runtime_support import configure_test_environment
configure_test_environment()

from app.domain.errors import ProviderBusy
from app.domain.operations import RequestNotSent
from app.infrastructure import pacer
from app.infrastructure.pacer import BULK, LIVE, PaceBusy, Pacer, Turns, bulk_work

try:
    from fakeredis import FakeAsyncRedis
    import lupa  # noqa: F401  (fakeredis runs Lua scripts with it)
except ImportError:
    FakeAsyncRedis = None

EVERY = 0.15
SLACK = 0.03
_caller = contextvars.ContextVar("caller", default=None)  # whose turn a pacer wait is for


class BrokenRedis:
    """Redis that cannot be reached."""
    def __init__(self):
        self.asked = 0

    async def eval(self, *args):
        self.asked += 1
        raise ConnectionError("Redis is down")


class PaceRules:
    """The rules, whatever keeps the turns. Subclasses give self.redis."""

    def pace(self, every=EVERY):
        self.count += 1
        return Pacer(f"db-{id(self)}-{self.count}", every=every, redis=self.redis)

    def setUp(self):
        self.count = 0
        self.log = []
        self.waits = []
        pacer._local.clear()

        def uniform(low, high):  # drawn once each time a caller waits and asks again
            self.waits.append(_caller.get())
            return random.uniform(low, high)
        patcher = patch.object(pacer, "random", SimpleNamespace(uniform=uniform))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def call(self, pace, label, *, timeout=3.0, runs=0.02, hold=None, until=None):
        """One call in its turn; logs when it started and ended. until: an event it runs until."""
        _caller.set(label)
        async with pace.turn(timeout) as turn:
            self.log.append((label, "start", time.monotonic()))
            if hold is not None:
                await turn.hold(hold)
            if until is not None:
                await until.wait()
            else:
                await asyncio.sleep(runs)
            self.log.append((label, "end", time.monotonic()))

    def waited(self, label):
        """How many times this caller waited and asked again."""
        return self.waits.count(label)

    async def in_line(self, pace):
        """How many callers wait in the line (the turn's holder is not in it)."""
        if isinstance(self.redis, BrokenRedis):
            turns = pacer._local.get(pace.name)
            return len(turns.waiting) if turns else 0
        return await self.redis.zcard(f"pace:{pace.name}:line")

    async def joined(self, pace, count):
        """Until `count` callers wait in the line; then a moment, so the next one's place is later."""
        for _ in range(400):
            if await self.in_line(pace) >= count:
                await asyncio.sleep(0.003)
                return
            await asyncio.sleep(0.005)
        self.fail(f"{count} callers never joined the line")

    async def started(self, label):
        for _ in range(400):
            if any(name == label and kind == "start" for name, kind, _ in self.log):
                return
            await asyncio.sleep(0.005)
        self.fail(f"{label} never got its turn")

    async def holding(self, pace):
        """A caller holding the turn until released: (its task, the release)."""
        release = asyncio.Event()
        task = asyncio.create_task(self.call(pace, "holder", until=release))
        await self.started("holder")
        return task, release

    def at(self, label, what="start"):
        return next(when for name, kind, when in self.log if name == label and kind == what)

    def order(self):
        return [name for name, kind, _ in sorted(self.log, key=lambda row: row[2]) if kind == "start"]

    # ---------------------------------------------------------------- one database

    async def test_calls_to_one_database_go_one_at_a_time_and_every_so_often(self):
        pace = self.pace()
        await asyncio.gather(*(self.call(pace, f"call {n}", runs=0.05) for n in range(4)))
        starts = sorted(self.at(f"call {n}") for n in range(4))
        for earlier, later in zip(starts, starts[1:]):
            self.assertGreaterEqual(later - earlier, EVERY - SLACK)
        self.assertEqual(len(starts), 4)

    async def test_a_slow_call_is_never_overlapped(self):
        pace = self.pace(every=0.05)
        slow = asyncio.create_task(self.call(pace, "slow", runs=0.3))
        await self.started("slow")
        await self.call(pace, "next")
        await slow
        self.assertGreaterEqual(self.at("next"), self.at("slow", "end"))

    async def test_other_databases_never_wait_for_it(self):
        first, other = self.pace(every=1.0), self.pace(every=1.0)
        await asyncio.gather(self.call(first, "first"), self.call(other, "other"))
        self.assertEqual((self.waited("first"), self.waited("other")), (0, 0))

    async def test_first_come_first_served(self):
        pace = self.pace()
        holder, release = await self.holding(pace)
        callers = []
        for n in (1, 2, 3):
            callers.append(asyncio.create_task(self.call(pace, f"clinic {n}")))
            await self.joined(pace, n)
        release.set()
        await asyncio.gather(holder, *callers)
        self.assertEqual(self.order(), ["holder", "clinic 1", "clinic 2", "clinic 3"])

    # ---------------------------------------------------------------- live first

    async def test_a_live_change_goes_before_bulk_work_that_waited_longer(self):
        pace = self.pace()

        async def bulk():
            with bulk_work():
                await self.call(pace, "first load")
        holder, release = await self.holding(pace)
        first_load = asyncio.create_task(bulk())
        await self.joined(pace, 1)
        front_desk = asyncio.create_task(self.call(pace, "front desk"))  # joins after it, goes before it
        await self.joined(pace, 2)
        release.set()
        await asyncio.gather(holder, first_load, front_desk)
        self.assertEqual(self.order(), ["holder", "front desk", "first load"])

    async def test_bulk_work_takes_a_turn_nobody_live_wants(self):
        pace = self.pace()
        with bulk_work():
            await self.call(pace, "first load")
        self.assertEqual(self.waited("first load"), 0)

    # ---------------------------------------------------------------- slowing down

    async def test_when_asked_to_slow_down_every_caller_waits_that_long(self):
        pace = self.pace()
        await self.call(pace, "told", hold=1.0)
        with self.assertRaises(PaceBusy) as raised:
            await self.call(pace, "short wait", timeout=0.2)
        self.assertEqual(self.waited("short wait"), 0)  # told at once, not after its whole wait
        self.assertGreater(raised.exception.retry_after, 0.2)  # longer than it could wait: why it was told
        await self.call(pace, "patient", timeout=2.0)
        self.assertGreaterEqual(self.at("patient") - self.at("told"), 1.0 - SLACK)

    async def test_a_shorter_hold_never_shortens_a_longer_one(self):
        pace = self.pace()
        await self.call(pace, "long", hold=0.5)
        turns = Turns(pace.name, self.redis)
        await turns.hold("someone else", 50)
        await self.call(pace, "after", timeout=2.0)
        self.assertGreaterEqual(self.at("after") - self.at("long"), 0.5 - SLACK)

    async def test_no_turn_in_time_sends_nothing_and_leaves_no_one_waiting_behind_it(self):
        pace = self.pace()
        sent = []

        async def impatient():
            try:
                async with pace.turn(0.1):
                    sent.append("impatient")
            except PaceBusy as exc:
                return exc

        holder, release = await self.holding(pace)
        busy = await impatient()
        self.assertIsInstance(busy, PaceBusy)
        self.assertIsNone(busy.retry_after)  # the system did not ask: our own turn was taken
        self.assertEqual(sent, [])
        self.assertEqual(await self.in_line(pace), 0)  # its place given up at once, not GONE_AFTER_MS later
        after = asyncio.create_task(self.call(pace, "next", timeout=2.0))
        await self.joined(pace, 1)
        release.set()
        await asyncio.gather(holder, after)

    async def test_a_cancelled_caller_gives_up_its_place(self):
        pace = self.pace()
        holder, release = await self.holding(pace)
        cancelled = asyncio.create_task(self.call(pace, "cancelled"))
        await self.joined(pace, 1)
        later = asyncio.create_task(self.call(pace, "later", timeout=2.0))  # gone after 5 s: it would fail
        await self.joined(pace, 2)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        self.assertEqual(await self.in_line(pace), 1)  # only the later one: the place was given up at once
        release.set()
        await asyncio.gather(holder, later)
        self.assertEqual(self.order(), ["holder", "later"])

    async def test_a_caller_whose_process_died_loses_its_place(self):
        pace = self.pace()
        with patch.object(pacer, "GONE_AFTER_MS", 300):
            async with pace.turn(1.0):
                await Turns(pace.name, self.redis).take("died", 0, 10_000)  # first in line, never asks again
            await self.call(pace, "next", timeout=2.0)  # first in line for ever otherwise: no turn in time
        self.assertEqual(self.order(), ["next"])

    async def test_a_turn_whose_process_died_frees_itself(self):
        pace = self.pace()
        taken, _, _ = await Turns(pace.name, self.redis).take("died", 0, 300)  # never given back
        self.assertTrue(taken)
        began = time.monotonic()
        await self.call(pace, "next", timeout=2.0)  # held for ever otherwise: no turn in time
        self.assertGreaterEqual(self.at("next") - began, 0.25)

    async def test_the_turn_is_given_back_when_the_call_fails(self):
        pace = self.pace()
        with self.assertRaises(RuntimeError):
            async with pace.turn(1.0):
                raise RuntimeError("the request failed")
        await self.call(pace, "next")  # kept, its lease (timeout + 30 s) would outlast next's 3 s
        self.assertEqual(self.order(), ["next"])


@unittest.skipIf(FakeAsyncRedis is None, 'needs pip install "fakeredis[lua]"')
class SharedInRedisTests(PaceRules, unittest.IsolatedAsyncioTestCase):
    """Every process shares the turns through Redis."""

    def setUp(self):
        super().setUp()
        self.redis = FakeAsyncRedis(decode_responses=True)

    async def test_two_processes_share_one_pace(self):
        name = f"db-{id(self)}-shared"
        api, worker = Pacer(name, every=EVERY, redis=self.redis), Pacer(name, every=EVERY, redis=self.redis)
        await asyncio.gather(self.call(api, "api"), self.call(worker, "worker"))
        self.assertGreaterEqual(abs(self.at("worker") - self.at("api")), EVERY - SLACK)

    async def test_nothing_is_left_in_redis_once_nobody_waits(self):
        pace = self.pace(every=0.05)
        await asyncio.gather(self.call(pace, "first"), self.call(pace, "second"))
        await asyncio.sleep(0.1)
        self.assertEqual(await self.redis.keys(f"pace:{pace.name}:*"), [])


class AloneInOneProcessTests(PaceRules, unittest.IsolatedAsyncioTestCase):
    """Redis cannot be reached: the same rules, kept in this process alone."""

    def setUp(self):
        super().setUp()
        self.redis = BrokenRedis()
        patcher = patch.object(pacer, "_warn")
        patcher.start()
        self.addCleanup(patcher.stop)


class RedisTroubleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        pacer._local.clear()
        pacer._warned_at = -pacer.WARN_EVERY

    async def test_redis_down_never_stops_a_call_and_is_logged_once_a_minute(self):
        redis = BrokenRedis()
        pace = Pacer("db-redis-down", every=0.05, redis=redis)
        with self.assertLogs("app.infrastructure.pacer", "WARNING") as logged:
            for _ in range(3):
                async with pace.turn(1.0):
                    pass
        self.assertEqual(len(logged.records), 1)
        self.assertGreater(redis.asked, 1)  # still asked each time: it is used again once back

    async def test_redis_failing_mid_call_never_fails_the_call(self):
        class FailsAfterTaking:
            asked = 0

            async def eval(self, *args):
                self.asked += 1
                if self.asked == 1:
                    return [1, 0, 0]  # the turn is taken
                raise ConnectionError("Redis went away")
        pace = Pacer("db-redis-goes", every=0.05, redis=FailsAfterTaking())
        with self.assertLogs("app.infrastructure.pacer", "WARNING"):
            async with pace.turn(1.0) as turn:
                await turn.hold(1.0)
        # Given back where it was taken, or freed by its lease: nothing is raised.

    async def test_no_pace_means_no_turn_and_no_redis(self):
        redis = MagicMock()
        async with Pacer("db-unpaced", every=0, redis=redis).turn(1.0) as turn:
            self.assertIsNone(turn)
        redis.eval.assert_not_called()


class PriorityTests(unittest.TestCase):
    def test_live_unless_inside_bulk_work_even_when_it_fails(self):
        self.assertEqual(pacer.priority(), LIVE)
        with self.assertRaises(ValueError):
            with bulk_work():
                self.assertEqual(pacer.priority(), BULK)
                raise ValueError("the first load failed")
        self.assertEqual(pacer.priority(), LIVE)


class OpenDentalPaceTests(unittest.IsolatedAsyncioTestCase):
    """One pace per OpenDental database: its customer key, or the DSO whose clinics share it."""

    def client(self, customer_key, clinic_number=1, shared_by=None):
        from types import SimpleNamespace
        from uuid import uuid4
        from app.integrations.practice.opendental.client import openDentalApi
        clinic = SimpleNamespace(id=uuid4(), is_disabled=False, clinic_number=clinic_number,
                                 shared_database_of=shared_by)
        return openDentalApi(clinic, {"developer_key": "developer", "customer_key": customer_key})

    def test_calls_with_the_same_key_share_its_pace(self):
        first, second, elsewhere = self.client("office-key", 1), self.client("office-key", 2), self.client("other-key")
        self.assertEqual(first.pace.name, second.pace.name)
        self.assertNotEqual(first.pace.name, elsewhere.pace.name)

    def test_clinics_of_a_dso_sharing_a_database_share_its_pace_whatever_their_keys(self):
        from uuid import uuid4
        dso = uuid4()
        first, second = self.client("harbour-key", 1, shared_by=dso), self.client("marina-key", 2, shared_by=dso)
        self.assertEqual(first.pace.name, second.pace.name)
        self.assertNotEqual(first.pace.name, self.client("harbour-key", 1, shared_by=uuid4()).pace.name)

    def test_the_key_itself_is_never_in_redis(self):
        self.assertNotIn("office-key", self.client("office-key").pace.name)

    def test_the_pace_is_the_setting(self):
        from app.config import Settings
        from app.integrations.practice.opendental import client as module
        with patch.object(module.settings, "opendental_pace_seconds", 0.5):
            self.assertEqual(self.client("office-key").pace.every, 0.5)
        self.assertEqual(Settings.model_fields["opendental_pace_seconds"].default, 1.0)  # once a second

    async def test_every_call_keeps_the_pace(self):
        from app.integrations.practice.opendental import client as module
        api = self.client("office-key")
        with patch.object(module, "call_provider") as call:
            call.return_value = []
            await api.list_operatories()
            await api.create_subscription({"WatchTable": "Appointment"})
        self.assertEqual([c.kwargs["pace"] for c in call.await_args_list], [api.pace, api.pace])

    def test_its_busy_error_is_no_outage_and_nothing_sent(self):
        from app.integrations.practice.opendental.client import (
            OPENDENTAL_ERRORS, OpenDentalBusyError, OpenDentalUnavailableError,
        )
        self.assertIs(OPENDENTAL_ERRORS.busy, OpenDentalBusyError)
        error = OpenDentalBusyError("slow down", retry_after=3.0)
        self.assertIsInstance(error, ProviderBusy)
        self.assertIsInstance(error, OpenDentalUnavailableError)  # older code that knows only "unavailable" waits
        self.assertIsInstance(error, RequestNotSent)  # the journal sends it again: it was never done
        self.assertEqual(error.retry_after, 3.0)


if __name__ == "__main__":
    unittest.main()
