"""What the cache server still has to be told (review, 2026-12-17).

A change saved while the cache server could not be reached left its pages as they were. Once the
server answered again, holding what it held before, a page built before the change was shown as
current until its own time ran out: minutes for today's pages, a day for a past day's sync logs.

So a scope whose number could not be raised (cache/versioned.py) is noted here, on the ops server:
another server, the one that keeps what must not be lost. Whoever next reads or drops a cache
tells the cache server what is noted first (versioned), so the first page read once it is back is
built from the database, not found as it was.

Each note is a generation of its own (a fresh mark for the scope, in place of any before it: one
telling covers every invalidation noted before it). Whoever tells the cache server takes off only
the generation it read, so an invalidation noted while another was being told is still owed, and
two processes that read the same one cannot take off a newer one between them (review, 2026-12-17:
it was a count, and each took one off: the first the one both had read, the second, late, one
noted since, which was then owed to nobody).

One Redis server for both (REDIS_CACHE_URL empty, as on a developer's machine): the server that
could not be reached is the only place there is, so nothing is noted. The failure is logged, and
the pages go by their own time, as before.
"""
import asyncio
import logging
from uuid import uuid4

from redis.exceptions import RedisError

from app.infrastructure.queue import cache_has_its_own_server, ops_redis

logger = logging.getLogger(__name__)

OWED = "cache_invalidations_owed"  # a hash: scope -> the generation the cache server has not had
WITHIN = 0.5                       # seconds one question to the ops server may take
LEDGER = ops_redis if cache_has_its_own_server else None

# Take off the generation that was told, and only that one, as one step on the Redis server: 1 it
# was taken off; 0 another process had already taken it off; 2 a newer one is noted, and stays.
TAKEN, GONE, NEWER = 1, 0, 2
TAKE_OFF = """
local noted = redis.call('hget', KEYS[1], ARGV[1])
if noted == ARGV[2] then
    redis.call('hdel', KEYS[1], ARGV[1])
    return 1
end
if noted then
    return 2
end
return 0
"""


async def note(scopes: tuple[str, ...]) -> bool:
    """The cache server could not be told these scopes changed: owed, from now, each under a new
    generation. False: nowhere to note it (one server), or the ops server did not answer either."""
    if LEDGER is None or not scopes:
        return False
    pipe = LEDGER.pipeline(transaction=False)
    for scope in scopes:
        pipe.hset(OWED, scope, uuid4().hex)
    try:
        await asyncio.wait_for(pipe.execute(), WITHIN)
    except (RedisError, OSError, asyncio.TimeoutError):
        logger.exception("Could not note %d cache scope(s) the cache server was not told of", len(scopes))
        return False
    return True


async def owed() -> dict[str, str] | None:
    """Each scope the cache server is owed, with the generation noted for it. None: not known (the
    ops server did not answer); the next look asks again."""
    if LEDGER is None:
        return {}
    try:
        noted = await asyncio.wait_for(LEDGER.hgetall(OWED), WITHIN)
    except (RedisError, OSError, asyncio.TimeoutError):
        logger.warning("Could not read what the cache server is owed", exc_info=True)
        return None
    return {_text(scope): _text(generation) for scope, generation in (noted or {}).items()}


async def told(generations: dict[str, str]) -> set[str]:
    """The cache server has been told of these scopes, as read (owed): each is taken off if the
    generation read is still the one noted. Returns the scopes noted again since, under a newer
    generation: still owed. Should this fail, they all stay noted and are told again, which does no
    harm (a number raised twice)."""
    if LEDGER is None or not generations:
        return set()
    pipe = LEDGER.pipeline(transaction=False)
    for scope, generation in generations.items():
        pipe.eval(TAKE_OFF, 1, OWED, scope, generation)
    try:
        results = await asyncio.wait_for(pipe.execute(), WITHIN)
    except (RedisError, OSError, asyncio.TimeoutError):
        logger.warning("Could not take off what the cache server was told", exc_info=True)
        return set()
    return {scope for scope, result in zip(generations, results) if result == NEWER}


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)
