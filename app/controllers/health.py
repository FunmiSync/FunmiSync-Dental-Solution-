import asyncio
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from app.infrastructure.database import ping_db
from app.infrastructure.queue import cache_redis, ops_redis

router = APIRouter(tags=["Health"])


async def _answers(redis) -> bool:
    try:
        return bool(await asyncio.wait_for(redis.ping(), timeout=3))
    except Exception:
        return False


@router.get("/health/ready")
async def readiness():
    database_ok, _ = await ping_db(check_schema=True)
    redis_ok = await _answers(ops_redis)
    # Reported, but never what makes FumiSync unready: without the cache server pages are read
    # from the database and the screens' live updates pause, while all the work goes on.
    cache_redis_ok = await _answers(cache_redis)
    ready = database_ok and redis_ok
    return JSONResponse(status_code=200 if ready else 503,
                        content={"status": "ready" if ready else "unavailable",
                                 "database": database_ok, "redis": redis_ok, "cache_redis": cache_redis_ok})
