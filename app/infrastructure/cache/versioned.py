"""Cache entries grouped in scopes that are invalidated as a whole, and rebuilt once at a time.

Versions. Each scope (one clinic's sync logs, one DSO's sync logs, one DSO's clinic list)
has a version number in Redis, and every entry built in the scope carries it in its key.
Invalidating the scope adds one to the number: entries with the old number are never read
again and expire on their own TTL. That is one INCR per change, where deleting by pattern
meant a SCAN through every key in Redis. It also settles a race deleting could not: a
request that started building before the change saves its result under the old number,
where nobody looks, instead of putting stale data back after the delete.

One rebuild at a time. When an entry is missing, the first request takes a short lock and
builds it; requests that miss the same entry meanwhile wait up to WAIT_FOR_BUILD for that
result instead of running the same queries. If the builder fails or is slow, they build it
themselves: a stuck lock costs time, never an answer.

Redis is optional here as everywhere: when it fails, the value is built and returned uncached.

A change the cache server was not told of (review, 2026-12-17). Invalidating runs after the change
is saved, so a cache server out of reach at that moment kept its old number, and once it answered
again a page built before the change was served as current until its own time ran out. A scope
whose number could not be raised is now noted as owed, on the ops server (owed_invalidations), and
whoever next reads or drops a cache here raises the owed numbers first (_tell_what_is_owed): each
process looks at most once every LOOK_EVERY. A scope this process knows is still owed is not read
from the cache at all: its pages are built from the database until the cache server has been told.
A read that arrives while this process is in the middle of a look waits for it, then reads the
number again: it never reads past the look to the number as it was (review, 2026-12-17).

All the scopes of one change go in one round trip, INVALIDATE_WITHIN at most: one after the other,
each could wait out Redis's own timeout while the person whose change was already saved waited.
"""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from uuid import uuid4

from redis.exceptions import RedisError

from app.infrastructure import owed_invalidations
from app.infrastructure.cache.resilience import decode_cached_text, encode_cache_payload, optional_cache
from app.infrastructure.queue import cache_redis

logger = logging.getLogger(__name__)

BUILD_LOCK_SECONDS = 10   # the longest one build keeps the others waiting
WAIT_FOR_BUILD = 3.0      # seconds a request waits for another request's build
POLL_EVERY = 0.05
INVALIDATE_WITHIN = 0.5   # seconds a saved change waits for the cache server, all its scopes together
LOOK_EVERY = 1.0          # how often a process looks for what the cache server is owed


def _version_key(scope: str) -> str:
    return f"cache_version:{scope}"


async def cached(scope: str, key: str, ttl_seconds: int, build: Callable[[], Awaitable[dict]]) -> dict:
    """The JSON value for key in scope: from the cache, or built (once) and cached."""
    version = await _version(scope)
    if version is None:  # Redis is not answering: no cache at all
        return await build()
    entry = f"{key}:v{version}"
    hit = await _get(entry)
    if hit is not None:
        logger.debug("Cache hit", extra={"scope": scope})
        return hit
    lock, token = f"{entry}:building", uuid4().hex
    claimed = await _claim(lock, token)
    if claimed is False:  # another request is building it
        hit = await _wait_for(entry, lock)
        if hit is not None:
            return hit
    try:
        value = await build()
        await _put(entry, value, ttl_seconds)
        return value
    finally:
        if claimed:
            await _release(lock, token)


NOTED = "cache_scopes_changed"


def note_changed(db, *scopes: str) -> None:
    """These scopes change when the session's work is saved: the session drops them right after
    its commit (database.AppSession). For writers that do not commit themselves, such as an
    audit row added to someone else's transaction."""
    db.info.setdefault(NOTED, set()).update(scopes)


async def invalidate_noted(db) -> None:
    """Drop the scopes noted on this session (once)."""
    scopes = db.info.pop(NOTED, None)
    if scopes:
        await invalidate(*sorted(scopes))


def forget_noted(db) -> None:
    """The noted work was rolled back: nothing changed."""
    db.info.pop(NOTED, None)


async def version_of(scope: str) -> str | None:
    """The scope's version now; None when Redis is not answering (cache.refreshing keys by it too)."""
    return await _version(scope)


async def invalidate(*scopes: str) -> None:
    """Every entry in these scopes is out of date from now on. Each scope on its own, so one
    that fails still lets the others through; together in one round trip, so a cache server
    that does not answer costs the caller INVALIDATE_WITHIN once, not Redis's timeout for each.

    A scope whose number could not be raised is noted as owed (owed_invalidations) and raised by
    the next reader or writer; until then this process builds its pages from the database."""
    scopes = tuple(dict.fromkeys(scopes))
    if not scopes:
        return
    missed = await _bump(scopes)
    if not missed:
        # The server answers: what it missed before, if anything. A look already under way is
        # doing just that: the change is saved, and its writer is not kept waiting for it.
        await _tell_what_is_owed(join=False)
        return
    if await owed_invalidations.note(missed):
        _OWED.here.update(missed)
        _OWED.look_at = 0.0  # the next read or write here looks at once
    elif owed_invalidations.LEDGER is not None:  # (one server: nowhere to note it, as before)
        logger.error("%d cache scope(s) could not be dropped, nor noted as owed: their pages stay as they are "
                     "until their own time runs out", len(missed))


# What this process knows of what the cache server is owed: when it looks next, the look under
# way now, if any, how many of its looks may have raised a number, and the scopes it knows are
# still owed (noted here, or found noted and not told yet).
_OWED = SimpleNamespace(look_at=0.0, looking=None, raised=0, here=set())


def forget_owed() -> None:
    """Start again as a new process would (tests)."""
    _OWED.look_at, _OWED.looking, _OWED.raised, _OWED.here = 0.0, None, 0, set()


async def _tell_what_is_owed(*, join: bool = True) -> bool:
    """Raise the numbers the cache server is owed, at most once every LOOK_EVERY in this process.
    Whether any was raised (a number read just before may have moved).

    One look at a time in a process. A caller that arrives while one is under way waits for it
    (join) and gets its answer, so it reads the number again once it has been raised. Before
    (review, 2026-12-17), the second of two requests for the same page found the look "done for
    this second" while the first was still raising the number, read the old one, and showed the
    page as it was before the change, next to the first one's fresh page."""
    looking = _OWED.looking
    if looking is not None and not looking.done() and looking.get_loop() is asyncio.get_running_loop():
        return await asyncio.shield(looking) if join else False
    now = time.monotonic()
    if now < _OWED.look_at:
        return False
    _OWED.look_at = now + LOOK_EVERY
    _OWED.looking = looking = asyncio.get_running_loop().create_future()
    raised = None
    try:
        raised = await _look()
        return raised
    finally:
        if raised is None:  # cut short (its request was cancelled): the next caller looks at once
            _OWED.look_at = 0.0
        if raised is not False:  # a number was raised, or may have been
            _OWED.raised += 1
        # Those waiting read the number again when any was raised, or when that is not known.
        looking.set_result(raised is not False)


async def _look() -> bool:
    """One look: read what is owed, raise those numbers, take off what was told."""
    known = set(_OWED.here)  # as the look began: a scope noted here meanwhile stays known
    generations = await owed_invalidations.owed()
    if generations is None:
        return False  # not known: what this process knows of stays as it is
    missed = set(await _bump(tuple(generations))) if generations else set()
    newer = await owed_invalidations.told({scope: generation for scope, generation in generations.items()
                                           if scope not in missed})
    _OWED.here -= known - missed
    _OWED.here |= missed | newer
    if newer:
        _OWED.look_at = 0.0  # noted again while it was being told: the next read or write looks at once
    return len(missed) < len(generations)


async def _wait_for(entry: str, lock: str) -> dict | None:
    waited = 0.0
    while waited < WAIT_FOR_BUILD:
        await asyncio.sleep(POLL_EVERY)
        waited += POLL_EVERY
        hit = await _get(entry)
        if hit is not None:
            return hit
        if not await _lock_held(lock):
            # The build is over: it saved the entry just before letting go, or it failed.
            return await _get(entry)
    return None


@optional_cache
async def _version(scope: str) -> str | None:
    """The scope's number; None while the cache server is still owed an invalidation of it, as
    far as this process knows: its pages are then built from the database."""
    raised = _OWED.raised
    version = await cache_redis.get(_version_key(scope))
    # Read again when a number may have been raised since: by the look made or waited for here,
    # or by one that began and ended while this read's answer was on its way.
    if await _tell_what_is_owed() or _OWED.raised != raised:
        version = await cache_redis.get(_version_key(scope))
    if scope in _OWED.here:
        return None
    return version or "0"


async def _bump(scopes: tuple[str, ...]) -> tuple[str, ...]:
    """Raise each scope's number: one round trip, INVALIDATE_WITHIN at most. The scopes it could
    not raise: all of them when the server did not answer (some may have been raised all the
    same, and are raised again later: twice does no harm)."""
    pipe = cache_redis.pipeline(transaction=False)
    for scope in scopes:
        # Version keys never expire: there is one per clinic and DSO, and if one could expire
        # its numbers would start again at 0, the number of entries that may still be cached.
        pipe.incr(_version_key(scope))
    try:
        results = await asyncio.wait_for(pipe.execute(raise_on_error=False), INVALIDATE_WITHIN)
    except (RedisError, OSError, asyncio.TimeoutError):
        logger.warning("The cache server did not take %d invalidation(s)", len(scopes), exc_info=True)
        return scopes
    missed = tuple(scope for scope, result in zip(scopes, results) if isinstance(result, Exception))
    if missed:
        logger.warning("The cache server refused %d invalidation(s): %r", len(missed),
                       next(result for result in results if isinstance(result, Exception)))
    return missed


@optional_cache
async def _get(entry: str) -> dict | None:
    return decode_cached_text(await cache_redis.get(entry))


@optional_cache
async def _put(entry: str, value: dict, ttl_seconds: int) -> None:
    await cache_redis.setex(entry, ttl_seconds, encode_cache_payload(value))


@optional_cache
async def _claim(lock: str, token: str) -> bool:
    return bool(await cache_redis.set(lock, token, nx=True, ex=BUILD_LOCK_SECONDS))


@optional_cache
async def _lock_held(lock: str) -> bool:
    return bool(await cache_redis.exists(lock))


# Delete the lock only if it still holds our token, as one step on the Redis server. Read
# and delete as two commands, our lock could expire between them and the next builder's be
# deleted instead, letting yet another request in to build the same entry.
RELEASE_IF_OURS = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


@optional_cache
async def _release(lock: str, token: str) -> None:
    await cache_redis.eval(RELEASE_IF_OURS, 1, lock, token)
