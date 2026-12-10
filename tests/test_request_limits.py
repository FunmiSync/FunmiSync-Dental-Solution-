"""Whose bucket a request counts in, and the CSRF check's answer to odd tokens (Codex review,
2026-12-09)."""
from collections import Counter
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment

configure_test_environment()

from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app.infrastructure import middleware
from app.infrastructure.middleware import RATE_LIMIT_MAX_REQUESTS, RateLimitMiddleware, webhook_feed
from app.security.csrf import verify_csrf

CLINIC_A, CLINIC_B, DSO = str(uuid4()), str(uuid4()), str(uuid4())


def request(path, *, method="POST", ip="203.0.113.7", token=None):
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({"type": "http", "method": method, "path": path, "root_path": "", "scheme": "https",
                    "server": ("api.example", 443), "headers": headers, "query_string": b"", "client": (ip, 5000)})


class BucketTests(unittest.TestCase):
    def setUp(self):
        self.limiter = RateLimitMiddleware(AsyncMock())

    def bucket(self, *args, **kwargs):
        return self.limiter._get_identifier(request(*args, **kwargs))

    def test_each_webhook_feed_has_its_own_bucket(self):
        buckets = {self.bucket(f"/webhook/ghl/{CLINIC_A}"), self.bucket(f"/webhook/ghl/{CLINIC_B}"),
                   self.bucket(f"/webhook/practice/opendental/{CLINIC_A}"),
                   self.bucket(f"/webhook/practice/opendental/dso/{DSO}")}
        self.assertEqual(len(buckets), 4)  # one IP, four feeds

    def test_a_feeds_bucket_is_per_sender_ip(self):
        self.assertNotEqual(self.bucket(f"/webhook/ghl/{CLINIC_A}", ip="198.51.100.1"),
                            self.bucket(f"/webhook/ghl/{CLINIC_A}", ip="198.51.100.2"))

    def test_a_feed_is_one_bucket_however_its_url_is_spelled(self):
        self.assertEqual(self.bucket(f"/webhook/ghl/{CLINIC_A}"), self.bucket(f"/webhook/ghl/{CLINIC_A.upper()}"))
        self.assertEqual(self.bucket(f"/webhook/practice/opendental/{CLINIC_A}"),
                         self.bucket(f"/webhook/practice/opendental/{CLINIC_A}/WatchTable"))

    def test_health_checks_have_their_own_bucket(self):
        self.assertEqual(self.bucket("/health/ready", method="GET"), "health:ip:203.0.113.7")
        self.assertEqual(self.bucket("/", method="GET"), "health:ip:203.0.113.7")
        self.assertEqual(self.bucket("/login", method="POST"), "ip:203.0.113.7")

    def test_what_is_not_a_webhook_delivery_counts_as_before(self):
        self.assertIsNone(webhook_feed("GET", f"/webhook/{CLINIC_A}/webhook-config"))  # a page, not a delivery
        self.assertIsNone(webhook_feed("GET", f"/webhook/ghl/{CLINIC_A}"))  # only a POST delivers
        self.assertIsNone(webhook_feed("POST", "/webhook/ghl/not-an-id"))
        self.assertIsNone(webhook_feed("POST", "/webhook/practice/opendental/dso/not-an-id"))
        with patch.object(middleware, "decode_token", return_value={"id": "user-1", "type": "access"}):
            self.assertEqual(self.bucket(f"/webhook/{CLINIC_A}/webhook-config", method="GET", token="t"), "user:user-1")
            self.assertTrue(self.bucket(f"/webhook/ghl/{CLINIC_A}", token="t").startswith("webhook:crm:"))


class LimitTests(unittest.IsolatedAsyncioTestCase):
    """Codex's case: one IP sends a clinic's 100 changes; another clinic and a health check from
    that IP still get through."""

    async def asyncSetUp(self):
        self.counts = Counter()

        async def count(_redis, key, _window):
            self.counts[key] += 1
            return self.counts[key]
        for active in (patch.object(middleware, "increment_window", count),
                       patch.object(middleware, "async_redis", AsyncMock(ttl=AsyncMock(return_value=30)))):
            active.start()
            self.addCleanup(active.stop)
        self.limiter = RateLimitMiddleware(AsyncMock())

    async def send(self, *args, **kwargs):
        async def call_next(_request):
            return Response("ok")
        return (await self.limiter.dispatch(request(*args, **kwargs), call_next)).status_code

    async def test_a_busy_clinic_holds_up_no_other_clinic_and_no_health_check(self):
        for _ in range(RATE_LIMIT_MAX_REQUESTS):
            self.assertEqual(await self.send(f"/webhook/practice/opendental/{CLINIC_A}"), 200)
        self.assertEqual(await self.send(f"/webhook/practice/opendental/{CLINIC_A}"), 429)  # its own limit stands
        self.assertEqual(await self.send(f"/webhook/practice/opendental/{CLINIC_B}"), 200)
        self.assertEqual(await self.send(f"/webhook/ghl/{CLINIC_A}"), 200)
        self.assertEqual(await self.send("/health/ready", method="GET"), 200)


class CsrfTests(unittest.TestCase):
    def check(self, cookie, header):
        verify_csrf(cookie, header, SimpleNamespace(url=SimpleNamespace(path="/kyc"), method="POST"))

    def test_a_token_with_other_characters_is_refused_not_a_crash(self):
        for cookie, header in (("token", "tokén"), ("tokén", "token"), ("ключ", "ключ2")):
            with self.subTest(cookie=cookie, header=header), self.assertRaises(HTTPException) as refused:
                self.check(cookie, header)
            self.assertEqual(refused.exception.status_code, 403)

    def test_matching_tokens_pass_and_different_ones_do_not(self):
        self.check("token", "token")
        with self.assertRaises(HTTPException):
            self.check("token", "other")
