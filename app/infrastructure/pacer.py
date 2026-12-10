"""The pace FumiSync calls an outside system at, kept across all its processes (the API and every
worker).

OpenDental takes one request a second from each customer key, and queues the rest; when that
queue is full it answers 429 Too Many Requests. Each request is run against the office's database,
on the office's own server. So a database's requests go one at a time, each starting at least
`every` seconds after the one before, whichever FumiSync process sends them: whose turn it is lives
in Redis. A clinic's own database is named by its customer key; the clinics of a DSO sharing one
database, each with its own key, by the DSO (opendental.client.database_pace).

Who goes first:
- LIVE, the default: a change someone just made, a person waiting on a page.
- BULK, inside bulk_work(): work nobody is waiting on (the first load, changes resent from the
  dead queue, the daily look at what each dental system sends). It takes a turn only when no
  LIVE call is waiting.
Otherwise first come, first served, so clinics sharing a database take turns.

When the system says to slow down, Turn.hold keeps every caller of that database waiting as
long as it asked. A caller that gets no turn within its wait raises PaceBusy: nothing was sent.

Redis down or failing: each process keeps the same rules on its own (not shared with other
processes), and the system's own queue absorbs the rest. Redis never stops a call.
"""
import asyncio
import logging
import random
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

from app.infrastructure.queue import async_redis

logger = logging.getLogger(__name__)

LIVE, BULK = "live", "bulk"
_priority: ContextVar[str] = ContextVar("pace_priority", default=LIVE)

POLL_SECONDS = 0.1             # how often a waiting caller asks whether its turn has come
GONE_AFTER_MS = 5_000          # a caller that stopped asking (its process died) loses its place
# A turn frees itself this long after the call's timeout, should its process die mid-call (a
# call can run past its timeout: connecting, sending and reading each have their own).
LEASE_EXTRA_SECONDS = 30
BEHIND_LIVE = 10 ** 13         # added to a BULK caller's place (milliseconds since 1970, ~1.7e12)
KEYS_KEPT_MS = 60_000          # a database's keys go once nobody has waited for a minute
HOLD = "hold:"                 # the turn's value while the system asked everyone to wait
WARN_EVERY = 60.0              # Redis trouble is logged at most this often per process


class PaceBusy(Exception):
    """No turn within the wait: nothing was sent. retry_after: how long the system asked every
    caller to wait, when it did."""

    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@contextmanager
def bulk_work():
    """Calls made inside take a turn only when no LIVE call is waiting."""
    token = _priority.set(BULK)
    try:
        yield
    finally:
        _priority.reset(token)


def priority() -> str:
    return _priority.get()


def _now_ms() -> int:
    return int(time.time() * 1000)


# ------------------------------------------------------------------ where turns are kept

# KEYS: the turn, the line (place of each waiting caller), when each waiter was last seen.
# ARGV: me, my place, now (ms), gone after (ms), lease (ms), keys kept (ms).
# Returns {taken, ms the turn is still held, 1 if held because the system asked}.
_TAKE = """
local gone = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', ARGV[3])
for _, waiter in ipairs(gone) do
  redis.call('ZREM', KEYS[2], waiter)
  redis.call('ZREM', KEYS[3], waiter)
end
redis.call('ZADD', KEYS[2], 'NX', ARGV[2], ARGV[1])
redis.call('ZADD', KEYS[3], tonumber(ARGV[3]) + tonumber(ARGV[4]), ARGV[1])
redis.call('PEXPIRE', KEYS[2], ARGV[6])
redis.call('PEXPIRE', KEYS[3], ARGV[6])
local left = redis.call('PTTL', KEYS[1])
if left == -1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[5])
  left = tonumber(ARGV[5])
end
if left > 0 then
  local holder = redis.call('GET', KEYS[1])
  if holder and string.sub(holder, 1, 5) == 'hold:' then
    return {0, left, 1}
  end
  return {0, left, 0}
end
local first = redis.call('ZRANGE', KEYS[2], 0, 0)
if first[1] ~= ARGV[1] then
  return {0, 0, 0}
end
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[5])
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
return {1, 0, 0}
"""

# KEYS: the turn. ARGV: me, how long the next caller still waits (ms). Only the turn's holder
# gives it back: a turn the system asked everyone to hold is left as it is.
_GIVE_BACK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  if tonumber(ARGV[2]) > 0 then
    redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
  else
    redis.call('DEL', KEYS[1])
  end
  return 1
end
return 0
"""

# KEYS: the turn. ARGV: me, the hold's value, how long (ms). Replaces the caller's own turn, or a
# shorter hold; never shortens a longer one.
_HOLD = """
if redis.call('GET', KEYS[1]) == ARGV[1] or redis.call('PTTL', KEYS[1]) < tonumber(ARGV[3]) then
  redis.call('SET', KEYS[1], ARGV[2], 'PX', ARGV[3])
end
return 1
"""

# KEYS: the line, when each waiter was last seen. ARGV: me.
_LEAVE = """
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""


@dataclass
class LocalTurns:
    """The same rules inside one process alone: what Turns falls back on while Redis fails."""
    holder: str | None = None
    until_ms: int = 0
    waiting: dict[str, list[int]] = field(default_factory=dict)  # me: [place, seen until]

    def take(self, me: str, place: int, now_ms: int, lease_ms: int) -> tuple[bool, int, bool]:
        for waiter, (_, seen_until) in list(self.waiting.items()):
            if seen_until <= now_ms:
                del self.waiting[waiter]
        self.waiting.setdefault(me, [place, 0])[1] = now_ms + GONE_AFTER_MS
        if self.holder is not None and self.until_ms > now_ms:
            return False, self.until_ms - now_ms, self.holder.startswith(HOLD)
        if min(self.waiting, key=lambda waiter: (self.waiting[waiter][0], waiter)) != me:
            return False, 0, False
        self.holder, self.until_ms = me, now_ms + lease_ms
        del self.waiting[me]
        return True, 0, False

    def give_back(self, me: str, wait_ms: int, now_ms: int) -> None:
        if self.holder == me:
            self.until_ms = now_ms + max(wait_ms, 0)

    def hold(self, me: str, hold_ms: int, now_ms: int) -> None:
        if self.holder == me or self.until_ms - now_ms < hold_ms:
            self.holder, self.until_ms = f"{HOLD}{me}", now_ms + hold_ms

    def leave(self, me: str) -> None:
        self.waiting.pop(me, None)


_local: dict[str, LocalTurns] = {}
_warned_at = -WARN_EVERY


def _warn(name: str, error: Exception) -> None:
    global _warned_at
    if time.monotonic() - _warned_at >= WARN_EVERY:
        _warned_at = time.monotonic()
        logger.warning("Redis cannot keep the shared pace; this process keeps it alone for now",
                       extra={"pace": name, "error": type(error).__name__})


class Turns:
    """One call's view of a database's turns: in Redis, shared by every process. Should Redis
    fail, the rest of the call keeps them in this process alone (LocalTurns)."""

    def __init__(self, name: str, redis=None):
        self.name = name
        self.redis = redis if redis is not None else async_redis
        self.turn, self.line, self.seen = (f"pace:{name}:turn", f"pace:{name}:line", f"pace:{name}:seen")
        self.local: LocalTurns | None = None

    def _alone(self, error: Exception) -> LocalTurns:
        _warn(self.name, error)
        self.local = _local.setdefault(self.name, LocalTurns())
        return self.local

    async def take(self, me: str, place: int, lease_ms: int) -> tuple[bool, int, bool]:
        """(taken, ms the turn is still held, whether it is held because the system asked)."""
        if self.local is None:
            try:
                taken, left, held = await self.redis.eval(
                    _TAKE, 3, self.turn, self.line, self.seen,
                    me, place, _now_ms(), GONE_AFTER_MS, lease_ms, KEYS_KEPT_MS)
                return bool(int(taken)), int(left), bool(int(held))
            except Exception as exc:
                self._alone(exc)
        return self.local.take(me, place, _now_ms(), lease_ms)

    async def give_back(self, me: str, wait_ms: int) -> None:
        """The next caller goes in wait_ms (none when it is 0 or less)."""
        if self.local is not None:
            return self.local.give_back(me, wait_ms, _now_ms())
        try:
            await self.redis.eval(_GIVE_BACK, 1, self.turn, me, max(wait_ms, 0))
        except Exception as exc:  # the turn frees itself when its lease ends
            _warn(self.name, exc)

    async def hold(self, me: str, hold_ms: int) -> None:
        if self.local is not None:
            return self.local.hold(me, hold_ms, _now_ms())
        try:
            await self.redis.eval(_HOLD, 1, self.turn, me, f"{HOLD}{me}", hold_ms)
        except Exception as exc:  # the system's own queue still says no
            _warn(self.name, exc)

    async def leave(self, me: str) -> None:
        if self.local is not None:
            return self.local.leave(me)
        try:
            await self.redis.eval(_LEAVE, 2, self.line, self.seen, me)
        except Exception as exc:  # its place goes after GONE_AFTER_MS anyway
            _warn(self.name, exc)


# ------------------------------------------------------------------ taking a turn

class Turn:
    """One call's turn. hold(): the system asked to slow down, so every caller waits that long."""

    def __init__(self, turns: Turns, me: str):
        self._turns, self._me = turns, me

    async def hold(self, seconds: float) -> None:
        await self._turns.hold(self._me, int(seconds * 1000))


@dataclass(frozen=True)
class Pacer:
    """name: what shares the pace (OpenDental: one database). every: seconds from one call's start
    to the next one's, at least; 0 sends at once, with no turn (the tests)."""
    name: str
    every: float
    redis: object = None  # the tests' Redis; the app's own when None

    @asynccontextmanager
    async def turn(self, timeout: float):
        """Wait for this call's turn, for at most `timeout` seconds (as long as the call itself may
        take), and hold it while the call runs. Gives a Turn, or None when there is no pace.
        Raises PaceBusy when no turn came: nothing was sent."""
        if self.every <= 0:
            yield None
            return
        me = uuid4().hex
        place = _now_ms() + (BEHIND_LIVE if priority() == BULK else 0)
        turns = Turns(self.name, self.redis)
        await self._take(turns, me, place, deadline=time.monotonic() + timeout,
                         lease_ms=int((timeout + LEASE_EXTRA_SECONDS) * 1000))
        started = time.monotonic()
        try:
            yield Turn(turns, me)
        finally:
            await turns.give_back(me, int((self.every - (time.monotonic() - started)) * 1000))

    async def _take(self, turns: Turns, me: str, place: int, *, deadline: float, lease_ms: int) -> None:
        try:
            while True:
                taken, left_ms, held = await turns.take(me, place, lease_ms)
                if taken:
                    return
                left = deadline - time.monotonic()
                if held and left_ms / 1000 > left:
                    raise PaceBusy(f"Asked to wait {left_ms / 1000:.0f} more seconds", retry_after=left_ms / 1000)
                if left <= 0:
                    raise PaceBusy("No free turn in time")
                await asyncio.sleep(min(POLL_SECONDS * random.uniform(0.5, 1.5), left))
        except BaseException:
            await turns.leave(me)  # its place goes to the next caller now
            raise
