"""Copies served at once and refreshed behind the scenes ("stale-while-revalidate"), for pages
that are slow to build and opened by many people at once: the Overview. Other pages keep
cache.versioned's cached().

A copy belongs to what it shows (a clinic, a DSO), never to a person: everyone allowed to see
it gets the same one. Its life:
    fresh  for its fresh time, give or take JITTER, so copies made together do not all go old
           at the same moment: served as it is;
    old    until KEEP_TIMES its fresh time: still served at once, marked refreshing, while one
           new copy is built behind the scenes;
    gone   after that, or once its scope is invalidated (cache.versioned's versions): the
           request waits for a new one.

One build per copy, across every server. The builder holds a lock in Redis and keeps it alive
(every KEEP_ALIVE_EVERY) while it waits in line and builds, so a slow build never lets a second
one start. In one server, everyone who needs the same copy shares one build task, which goes on
if the person who started it leaves. Nobody builds a copy someone else is building: they wait
for it. A builder that stops (its server restarted) lets its lock run out within LOCK_SECONDS,
and the next request builds.

Lines. Builds wait their turn: at most LINES[line] at once in each server process, so a crowd
opening the Overview cannot take the database connections logins and webhooks need. The group
(DSO) pages have their own line: a big group's slow build never holds up a clinic's.

Redis down: each server process keeps fresh copies in its own memory (at most MEMORY_COPIES),
still built once each. It cannot hear of changes then, so nothing old is served from memory.

STATS counts what was served and logs it once a minute per process. The targets: above 95%
answered from a copy, those answers under 100 ms at the 95th percentile, and one build per
copy per fresh time.
"""
import asyncio
import logging
import math
import random
import time
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from app.infrastructure.cache.resilience import decode_cached_text, encode_cache_payload, optional_cache
from app.infrastructure.cache.versioned import RELEASE_IF_OURS, version_of
from app.infrastructure.queue import cache_redis

logger = logging.getLogger(__name__)

KEEP_TIMES = 6            # a copy is served (old, while refreshed) until 6 times its fresh time
JITTER = 0.1              # fresh time ± 10%
LOCK_SECONDS = 15         # a builder that stopped holds its copy up this long
KEEP_ALIVE_EVERY = 5      # a running builder renews its lock this often
BUILD_TIMEOUT = 60        # a build taking longer has failed
WAIT_AT_MOST = BUILD_TIMEOUT + LOCK_SECONDS  # a request waiting for a copy, at most
POLL_EVERY = 0.1          # how often a request looks for a copy another server is building
REST_AFTER_FAILURE = 10   # a refresh that failed is tried again after this long, not at every request
LINES = {"clinic": 2, "group": 1}  # builds at once per server process
MEMORY_COPIES = 256       # copies kept in a server's memory while Redis is down
REPORT_EVERY = 60


class CopyTimedOut(Exception):
    """A request waited WAIT_AT_MOST for a copy. Its build goes on: the next request may find it."""


@dataclass(frozen=True)
class Copy:
    value: dict
    built_at: datetime         # when its data was read
    refreshing: bool = False   # it is old: a newer copy is being made


def _clock() -> float:
    return time.time()


async def copy_of(scope: str, key: str, *, fresh_seconds: float, line: str,
                  build: Callable[[], Awaitable[dict]]) -> Copy:
    """The copy for key in scope. build makes a new one (JSON-ready); it runs on its own, so it
    must not use the request's database session: a refresh goes on after the request ends."""
    asked = time.perf_counter()
    version = await version_of(scope)
    if version is None:  # Redis is not answering
        return await _from_memory(key, fresh_seconds, line, build, asked)
    entry = f"{key}:v{version}"
    record = await read_copy(entry)
    if record is not None and _clock() < record["keep_until"]:
        old = _clock() >= record["fresh_until"]
        if old:
            await _refresh_behind_the_scenes(entry, fresh_seconds, line, build)
        STATS.answered("old" if old else "fresh", asked)
        return _copy(record, refreshing=old)
    record = await _wait_for_new(entry, lambda: _make(entry, fresh_seconds, line, build, behind=False))
    STATS.answered("waited", asked)
    return _copy(record)


def building_now() -> bool:
    """Whether this process is building a copy (tests wait for builds behind the scenes)."""
    return bool(_here().flights)


# --------------------------------------------------------------------------- one build per copy

async def _wait_for_new(flight: str, make: Callable[[], Coroutine]) -> dict:
    """Join the build of this copy running in this process, or start one; wait for its copy."""
    deadline = time.perf_counter() + WAIT_AT_MOST
    while True:
        task = _here().flights.get(flight)
        if task is None or task.done():
            task = _start(flight, make())
        try:
            record = await asyncio.wait_for(asyncio.shield(task), max(0.0, deadline - time.perf_counter()))
        except TimeoutError:
            STATS.count("gave_up")
            raise CopyTimedOut(f"No copy after {WAIT_AT_MOST} s") from None
        if record is not None:
            return record
        # That was a refresh that found another server building the copy: wait for theirs.


def _start(flight: str, work: Coroutine) -> asyncio.Task:
    flights = _here().flights
    task = asyncio.create_task(work)
    flights[flight] = task

    def finished(done: asyncio.Task) -> None:
        if flights.get(flight) is done:
            del flights[flight]
        if not done.cancelled():
            done.exception()  # taken: whoever waited was told; nobody else needs to be
    task.add_done_callback(finished)
    return task


async def _refresh_behind_the_scenes(entry: str, fresh_seconds: float, line: str, build) -> None:
    if await _resting(entry) or entry in _here().flights:
        return
    _start(entry, _make(entry, fresh_seconds, line, build, behind=True))


async def _make(entry: str, fresh_seconds: float, line: str, build, *, behind: bool) -> dict | None:
    """Build the copy unless another server is building it; then wait for theirs, or, behind
    the scenes, leave it to them (None)."""
    lock = f"{entry}:building"
    while True:
        token = uuid4().hex
        claimed = await _claim(lock, token)
        if claimed is False:
            if behind:
                return None
            record = await _watch(entry, lock)
            if record is not None:
                return record
            continue  # their build ended without a copy: build it here
        try:  # claimed None: Redis stopped answering just now; built anyway, without the lock
            record = await _build(fresh_seconds, line, build, lock=lock if claimed else None, token=token,
                                  behind=behind)
            await _write(entry, record)  # before letting go: whoever watches the lock finds it
            return record
        except Exception:
            if not behind:
                raise
            await _rest(entry)  # the old copy is served meanwhile
            return None
        finally:
            if claimed:
                await _release(lock, token)


async def _watch(entry: str, lock: str) -> dict | None:
    """Wait while another server builds the copy: it, once written; None if that build ended
    without one (it failed, or its server stopped and the lock ran out)."""
    while True:
        await asyncio.sleep(POLL_EVERY)
        record = await read_copy(entry)
        if record is not None and _clock() < record["fresh_until"]:
            return record
        if not await _held(lock):
            record = await read_copy(entry)  # written just before the lock went
            return record if record is not None and _clock() < record["fresh_until"] else None


async def _build(fresh_seconds: float, line: str, build, *, lock: str | None, token: str, behind: bool) -> dict:
    queued = time.perf_counter()
    started = queued
    try:
        async with _kept_alive(lock, token):
            async with _here().lines[line]:
                started, built = time.perf_counter(), _clock()
                value = await asyncio.wait_for(build(), BUILD_TIMEOUT)
    except Exception:
        STATS.count("failed")
        logger.exception("Could not build an Overview copy (%s)",
                         "behind the scenes" if behind else "someone is waiting for it")
        raise
    seconds = time.perf_counter() - started
    STATS.built(seconds, behind=behind)
    logger.info("Built an Overview copy in %.2f s, after %.2f s in line%s", seconds, started - queued,
                " (behind the scenes)" if behind else "")
    return _record(value, built=built, fresh_seconds=fresh_seconds)


@asynccontextmanager
async def _kept_alive(lock: str | None, token: str):
    """Renew the build lock while the build waits in line and runs."""
    if lock is None:
        yield
        return

    async def renew():
        while True:
            await asyncio.sleep(KEEP_ALIVE_EVERY)
            if not await _extend(lock, token):
                STATS.count("lock_lost")
                logger.warning("An Overview build lost its lock: another server may build the same copy")
                return
    renewing = asyncio.create_task(renew())
    try:
        yield
    finally:
        renewing.cancel()
        with suppress(asyncio.CancelledError):
            await renewing


def _here() -> SimpleNamespace:
    """This process's builds and lines, on the event loop that serves it."""
    loop = asyncio.get_running_loop()
    if _HERE.loop is not loop:  # a new loop (tests start one each): its own builds and lines
        _HERE.loop, _HERE.flights = loop, {}
        _HERE.lines = {name: asyncio.Semaphore(size) for name, size in LINES.items()}
    return _HERE


_HERE = SimpleNamespace(loop=None, flights={}, lines={})


# --------------------------------------------------------------------------- the copies

def _record(value: dict, *, built: float, fresh_seconds: float) -> dict:
    fresh_for = fresh_seconds * random.uniform(1 - JITTER, 1 + JITTER)
    return {"built": built, "fresh_until": built + fresh_for, "keep_until": built + fresh_for * KEEP_TIMES,
            "value": value}


def _copy(record: dict, *, refreshing: bool = False) -> Copy:
    return Copy(value=record["value"], built_at=datetime.fromtimestamp(record["built"], timezone.utc),
                refreshing=refreshing)


async def write_copy(entry: str, value: dict, *, built: float, fresh_seconds: float) -> None:
    """Save a copy as a builder does (tests play another server with it)."""
    await _write(entry, _record(value, built=built, fresh_seconds=fresh_seconds))


@optional_cache
async def read_copy(entry: str) -> dict | None:
    record = decode_cached_text(await cache_redis.get(entry))
    if not isinstance(record, dict) or not {"built", "fresh_until", "keep_until", "value"} <= record.keys():
        return None
    return record


@optional_cache
async def _write(entry: str, record: dict) -> None:
    keep = max(1, math.ceil(record["keep_until"] - _clock()))
    payload = await asyncio.to_thread(encode_cache_payload, record)  # a group's year: large to encrypt
    await cache_redis.set(entry, payload, ex=keep)


def _ms(seconds: float) -> int:
    return max(1, int(seconds * 1000))


@optional_cache
async def _claim(lock: str, token: str) -> bool:
    return bool(await cache_redis.set(lock, token, nx=True, px=_ms(LOCK_SECONDS)))


# Renew the lock only if it still holds our token, as one step on the Redis server.
EXTEND_IF_OURS = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""


@optional_cache
async def _extend(lock: str, token: str) -> bool:
    return bool(await cache_redis.eval(EXTEND_IF_OURS, 1, lock, token, _ms(LOCK_SECONDS)))


@optional_cache
async def _release(lock: str, token: str) -> None:
    await cache_redis.eval(RELEASE_IF_OURS, 1, lock, token)


@optional_cache
async def _held(lock: str) -> bool:
    return bool(await cache_redis.exists(lock))


@optional_cache
async def _rest(entry: str) -> None:
    await cache_redis.set(f"{entry}:resting", "1", px=_ms(REST_AFTER_FAILURE))


@optional_cache
async def _resting(entry: str) -> bool:
    return bool(await cache_redis.exists(f"{entry}:resting"))


# --------------------------------------------------------------------------- Redis down

_MEMORY: OrderedDict[str, dict] = OrderedDict()


async def _from_memory(key: str, fresh_seconds: float, line: str, build, asked: float) -> Copy:
    record = _MEMORY.get(key)
    if record is not None and _clock() < record["fresh_until"]:
        _MEMORY.move_to_end(key)
        STATS.count("from_memory")
        STATS.answered("fresh", asked)
        return _copy(record)
    record = await _wait_for_new(f"memory:{key}", lambda: _make_in_memory(key, fresh_seconds, line, build))
    STATS.answered("waited", asked)
    return _copy(record)


async def _make_in_memory(key: str, fresh_seconds: float, line: str, build) -> dict:
    record = await _build(fresh_seconds, line, build, lock=None, token="", behind=False)
    _MEMORY[key] = record
    _MEMORY.move_to_end(key)
    while len(_MEMORY) > MEMORY_COPIES:
        _MEMORY.popitem(last=False)
    return record


def forget_memory() -> None:
    _MEMORY.clear()


# --------------------------------------------------------------------------- what it served

class Stats:
    """What the cache did in this process since its last report."""

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self.counts = Counter()
        self.answer_ms: list[float] = []
        self.build_seconds: list[float] = []
        self.since = time.monotonic()

    def count(self, what: str) -> None:
        self.counts[what] += 1

    def answered(self, how: str, asked: float) -> None:
        """how: fresh, old (both from a copy) or waited (for a build)."""
        self.counts[how] += 1
        if how != "waited" and len(self.answer_ms) < 10_000:
            self.answer_ms.append((time.perf_counter() - asked) * 1000)
        self.report()

    def built(self, seconds: float, *, behind: bool) -> None:
        self.counts["refreshed" if behind else "built"] += 1
        self.build_seconds.append(seconds)

    def report(self, *, force: bool = False) -> None:
        elapsed = time.monotonic() - self.since
        if elapsed < REPORT_EVERY and not force:
            return
        c = self.counts
        answers = c["fresh"] + c["old"] + c["waited"]
        if answers or c["built"] or c["refreshed"] or c["failed"]:
            from_copy = c["fresh"] + c["old"]
            ms = sorted(self.answer_ms)
            p95 = ms[max(0, math.ceil(0.95 * len(ms)) - 1)] if ms else 0
            logger.info(
                "Overview cache, last %d s: %d answers, %d%% from a copy (%d fresh, %d old), %d waited for a build; "
                "%d built, %d refreshed behind the scenes, slowest %.1f s; from a copy p95 %d ms; "
                "%d failed, %d gave up waiting, %d lost a lock%s",
                elapsed, answers, round(100 * from_copy / answers) if answers else 100, c["fresh"], c["old"],
                c["waited"], c["built"], c["refreshed"], max(self.build_seconds, default=0.0), p95, c["failed"],
                c["gave_up"], c["lock_lost"],
                f"; Redis down: {c['from_memory']} from a server's memory" if c["from_memory"] else "")
        self.reset()


STATS = Stats()
