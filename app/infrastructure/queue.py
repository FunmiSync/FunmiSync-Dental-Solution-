"""FumiSync's two Redis servers, and the job queues on the first.

ops_redis (REDIS_URL): what must not be lost. The job queues (clinic lines, emails), the dental
systems' pace, rate limits, sign-in attempts, and the marks that decide when work runs again.
Its server evicts nothing (noeviction): full, it refuses a write instead of dropping a job.

cache_redis (REDIS_CACHE_URL): what can be built again. Page caches, the dental systems' sign-in
token, and the live updates the sync-log screens listen to (publisher and listeners must share
one server, so both are here). Full, its server drops the entries that have a lifetime
(volatile-lru): every cached value has one, while the cache version numbers
(cache/versioned.py) have none on purpose, so they are never dropped. Down, pages are read from
the database instead (cache/resilience.py) and the screens' live updates pause; nothing fails.

REDIS_CACHE_URL empty: both are the one server at REDIS_URL, as before the two were split.
"""
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from rq import Queue

from app.config import settings


def _app_client(url: str) -> AsyncRedis:
    return AsyncRedis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)


ops_redis = _app_client(settings.redis_url)
cache_redis = _app_client(settings.redis_cache_url) if settings.redis_cache_url.strip() else ops_redis
# The cache has a server of its own: what it could not be told while it was out of reach is then
# noted on the ops server, and told once it answers again (owed_invalidations).
cache_has_its_own_server = cache_redis is not ops_redis


async def disconnect_app_redis() -> None:
    """Close both clients' connections (one client when they are the same server)."""
    for client in {id(client): client for client in (ops_redis, cache_redis)}.values():
        await client.connection_pool.disconnect()


# RQ only supports a synchronous, binary Redis client; enqueue from async code
# through run_in_threadpool so it never blocks the event loop.
queue_redis = Redis.from_url(settings.redis_url, decode_responses=False,
                             socket_connect_timeout=2, socket_timeout=2)
appointments_queue = Queue("appointments", connection=queue_redis)
# Alert emails: their own queue, which the worker serves after clinic lines.
alert_emails_queue = Queue("alert_emails", connection=queue_redis)
# Account and team emails (sign-up codes, invites): their own queue, which the worker serves
# first: someone is waiting at a screen for their code.
account_emails_queue = Queue("account_emails", connection=queue_redis)
