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
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import uuid4

from app.infrastructure.cache.resilience import decode_cached_text, encode_cache_payload, optional_cache
from app.infrastructure.queue import cache_redis

logger = logging.getLogger(__name__)

BUILD_LOCK_SECONDS = 10   # the longest one build keeps the others waiting
WAIT_FOR_BUILD = 3.0      # seconds a request waits for another request's build
POLL_EVERY = 0.05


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
    that fails still lets the others through."""
    for scope in scopes:
        await _bump(scope)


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
async def _version(scope: str) -> str:
    return await cache_redis.get(_version_key(scope)) or "0"


@optional_cache
async def _bump(scope: str) -> None:
    # Version keys never expire: there is one per clinic and DSO, and if one could expire
    # its numbers would start again at 0, the number of entries that may still be cached.
    await cache_redis.incr(_version_key(scope))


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
