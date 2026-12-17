import asyncio
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from app.infrastructure.database import ping_db
from app.infrastructure.queue import cache_redis, ops_redis

router = APIRouter(tags=["Health"])

NEEDED_WITHIN = 3    # seconds the ops server has to answer
OPTIONAL_WITHIN = 1  # and the cache server, which readiness never depends on


async def _answers(redis, *, within: float) -> bool:
    try:
        return bool(await asyncio.wait_for(redis.ping(), timeout=within))
    except Exception:
        return False


@router.get("/health/ready")
async def readiness():
    # All three asked at once (review, 2026-12-17: one after the other, a cache server that did
    # not answer held the check up for its whole wait, after the others had answered).
    # The cache server is reported, but never what makes FumiSync unready: without it pages are
    # read from the database and the screens' live updates pause, while all the work goes on.
    (database_ok, _), redis_ok, cache_redis_ok = await asyncio.gather(
        ping_db(check_schema=True), _answers(ops_redis, within=NEEDED_WITHIN),
        _answers(cache_redis, within=OPTIONAL_WITHIN))
    ready = database_ok and redis_ok
    return JSONResponse(status_code=200 if ready else 503,
                        content={"status": "ready" if ready else "unavailable",
                                 "database": database_ok, "redis": redis_ok, "cache_redis": cache_redis_ok})
