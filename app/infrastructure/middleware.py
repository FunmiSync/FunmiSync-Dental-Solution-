import json
import logging
import re
from typing import Callable
import uuid
from uuid import UUID
from fastapi import Request, Response, status
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from app.infrastructure.queue import async_redis
from app.security.oauth2 import decode_token
from app.infrastructure.rate_counter import increment_window


log = logging.getLogger(__name__)

RATE_LIMIT_MAX_REQUESTS = 100
RATE_LIMIT_WINDOW_SECONDS = 60

# NexHealth sends every practice's messages to one address; the practice is named in the body.
NEXHEALTH_WEBHOOK = "/webhook/practice/nexhealth"
NEXHEALTH_BODY_READ = 256 * 1024  # a message larger than this is not read for its practice
_SUBDOMAIN = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")

class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request:Request, call_next: Callable,)-> Response: 
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        
    
        identifier = await self._identifier(request)
        key = f"rl:{identifier}"
        try: 
            current_count = await increment_window(async_redis, key, RATE_LIMIT_WINDOW_SECONDS)

            if current_count > RATE_LIMIT_MAX_REQUESTS:
                ttl = await async_redis.ttl(key)
                retry_after = ttl if ttl and ttl >  0 else RATE_LIMIT_WINDOW_SECONDS   #type: ignore[arg-type]
                log.warning("Rate limit hit for %s: retry_after=%s method=%s path=%s",
                            identifier, retry_after, request.method, request.url.path)
                response =  JSONResponse(
                    status_code= status.HTTP_429_TOO_MANY_REQUESTS , 
                    content = {
                        "detail" : "Too Many Request",
                        "retry_after" : retry_after
                    }
                )
                response.headers["Retry-After"] = str(retry_after)
                response.headers["X-Request-ID"] = request_id
                return response
            
        except Exception as exec : 
            log.error("Rate limiting skipped due to redis failure", 
                      exc_info= exec, 
                      extra = {
                "identifier": identifier,
            })

        
        response =  await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response 
    

    async def _identifier(self, request: Request) -> str:
        """NexHealth's one address carries every practice's messages: each practice (subdomain and
        location, read from the body) has its own bucket, per sender IP like every feed, so a busy
        practice never holds up another's (review, 2026-12-16: the 101st delivery of 100
        practices was refused). The route reads the same body after."""
        if request.method == "POST" and request.url.path.rstrip("/") == NEXHEALTH_WEBHOOK:
            try:
                feed = await nexhealth_feed(request)
            except Exception:  # the body could not be read: counted, never a crash
                feed = "practice:nexhealth:unread"
            return f"webhook:{feed}:ip:{self._get_client_ip(request)}"
        return self._get_identifier(request)

    def _get_identifier(self, request : Request) -> str :
        """Whose bucket a request counts in (Codex review, 2026-12-09). Health checks and each
        webhook feed have their own, so clinics sharing an IP (a proxy, a CRM's senders) never
        hold up each other's changes, and a busy clinic never makes the API look unhealthy. A
        feed's bucket is per sender IP as well: someone who learns its URL cannot fill it for
        the clinic from elsewhere."""
        path = request.url.path
        if path == "/" or path.startswith("/health/"):
            return f"health:ip:{self._get_client_ip(request)}"
        feed = webhook_feed(request.method, path)
        if feed is not None:
            return f"webhook:{feed}:ip:{self._get_client_ip(request)}"
        user_id = self._get_user_id_from_token(request)
        if user_id is not None :
            return f"user:{user_id}"
        return f"ip:{self._get_client_ip(request)}"
    
    def _get_client_ip(self, request: Request) -> str:
        # Uvicorn applies forwarding only from its configured trusted proxies.
        # Never let arbitrary caller headers select a rate-limit identity here.
        client = request.client
        if client and client.host:
            return client.host 
        return "unknown"
    def _get_user_id_from_token(self, request: Request):
        auth_header = request.headers.get("Authorization")
        parts = (auth_header or "").split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1]
        try:
            payload = decode_token(token)
        except Exception :
            return None
        
        return payload.get("id") if payload.get("type") == "access" else None


def webhook_feed(method: str, path: str) -> str | None:
    """The webhook feed a request is for: one clinic's CRM or dental system, or a DSO's shared
    dental-system database. None when it is not a webhook delivery (or names no valid id)."""
    if method != "POST":
        return None
    parts = path.strip("/").split("/")
    if len(parts) < 3 or parts[0] != "webhook":
        return None
    if parts[1] == "practice":
        if len(parts) >= 5 and parts[3] == "dso":
            dso_id = _uuid(parts[4])
            return f"practice:dso:{dso_id}" if dso_id else None
        clinic_id = _uuid(parts[3]) if len(parts) >= 4 else None
        return f"practice:{clinic_id}" if clinic_id else None
    clinic_id = _uuid(parts[2]) if len(parts) == 3 else None
    return f"crm:{clinic_id}" if clinic_id else None


async def nexhealth_feed(request: Request) -> str:
    """The practice a NexHealth message is for, as its bucket's name; one bucket for what names
    none (or is too large to read for it)."""
    unread = "practice:nexhealth:unread"
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or len(length) > 12 or int(length) > NEXHEALTH_BODY_READ):
        return unread
    body = await request.body()
    if len(body) > NEXHEALTH_BODY_READ:
        return unread
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return unread
    if not isinstance(data, dict):
        return unread
    subdomain = data.get("subdomain")
    payload = data.get("data")
    appointment = payload.get("appointment") if isinstance(payload, dict) else None
    location = appointment.get("location_id") if isinstance(appointment, dict) else None
    if not isinstance(subdomain, str) or not _SUBDOMAIN.fullmatch(subdomain.strip().lower()):
        return unread
    location = str(location).strip() if isinstance(location, (int, str)) and not isinstance(location, bool) else ""
    if not location.isdigit() or len(location) > 20:
        return f"practice:nexhealth:{subdomain.strip().lower()}"
    return f"practice:nexhealth:{subdomain.strip().lower()}:{int(location)}"


def _uuid(text: str) -> str | None:
    """The id in one spelling, so its bucket is one bucket; None when it is not an id."""
    try:
        return str(UUID(text))
    except ValueError:
        return None
