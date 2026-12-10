"""How every call to an outside system is sent (app.infrastructure.http_client).

- One client per event loop, reused from call to call, so open connections are reused instead
  of a new connection (and handshake) for every request and every retry. The API closes its
  client when it stops; each worker job closes its own as the job ends.
- No cookie one clinic's answer sets is ever sent with another clinic's request.
- Reads are tried again after a random wait under a ceiling that doubles (1, 2, 4, 8 s), so
  workers that failed together do not come back together; or after as long as the system asks
  (Retry-After). Never more than 20 seconds of waiting in all: longer is the caller's to wait.
The answers come from httpx.MockTransport: no request leaves this machine.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from email.utils import format_datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from runtime_support import configure_test_environment
configure_test_environment()

from app.domain.errors import ProviderBusy, ProviderUnavailable
from app.domain.operations import RequestNotSent
from app.infrastructure import http_client
from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.http_client import ProviderErrors, call_provider, retry_with_backoff
from app.infrastructure.pacer import PaceBusy


class VendorUnavailable(ProviderUnavailable):
    pass


async def get(url="https://provider.invalid/patients", **headers):
    return await call_provider(method="GET", url=url, headers=headers, breaker=MagicMock(),
                               errors=ProviderErrors(name="Vendor"))


def failing(status, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return httpx.HTTPStatusError("failed", request=httpx.Request("GET", "https://provider.invalid/patients"),
                                 response=httpx.Response(status, headers=headers))


class SharedClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await http_client.close_shared_client()

    def serve(self, answer):
        """The shared client, answered by `answer(request)` instead of a server."""
        client = http_client._new_client(transport=httpx.MockTransport(answer))
        patcher = patch.object(http_client, "_new_client", return_value=client)
        made = patcher.start()
        self.addCleanup(patcher.stop)
        return made

    async def test_calls_reuse_one_client(self):
        paths = []
        made = self.serve(lambda request: paths.append(request.url.path) or httpx.Response(200, json={}))
        for path in ("/patients", "/appointments", "/patients"):
            await get(f"https://provider.invalid{path}")
        self.assertEqual(paths, ["/patients", "/appointments", "/patients"])
        made.assert_called_once()  # one client, so its open connections are reused

    async def test_the_client_has_connection_limits(self):
        with patch.object(http_client.httpx, "AsyncClient") as made:
            http_client._new_client()
        self.assertEqual(made.call_args.kwargs["limits"],
                         httpx.Limits(max_connections=50, max_keepalive_connections=10, keepalive_expiry=30))

    async def test_a_cookie_one_clinics_answer_sets_is_never_sent_for_another(self):
        cookies = []

        def answer(request):
            cookies.append(request.headers.get("cookie"))
            return httpx.Response(200, json={}, headers={"Set-Cookie": "session=clinic-a; Path=/"})
        self.serve(answer)
        await get(Authorization="clinic-a-key")
        await get(Authorization="clinic-b-key")
        self.assertEqual(cookies, [None, None])

    async def test_closing_ends_the_client_and_the_next_call_opens_a_new_one(self):
        first = http_client.shared_client()
        await http_client.close_shared_client()
        self.assertTrue(first.is_closed)
        self.assertIsNot(http_client.shared_client(), first)


class EventLoopTests(unittest.TestCase):
    """A client belongs to the event loop it was made on; each worker job runs its own loop."""

    def test_each_event_loop_has_its_own_client(self):
        async def client():
            return http_client.shared_client()
        first, second = asyncio.run(client()), asyncio.run(client())
        self.assertIsNot(first, second)

    def test_each_worker_job_closes_its_client_as_it_ends(self):
        from app.infrastructure.workers import appointments as worker

        async def job():
            return http_client.shared_client()
        with patch.object(worker.async_redis.connection_pool, "disconnect", AsyncMock()):
            client = asyncio.run(worker._run_job(job()))
        self.assertTrue(client.is_closed)


class ApiLifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_api_closes_its_client_when_it_stops(self):
        import main
        with patch.object(main, "verify_db_on_start", AsyncMock()):
            async with main.lifespan(main.app):
                client = http_client.shared_client()
            self.assertTrue(client.is_closed)


class RetryWaitTests(unittest.IsolatedAsyncioTestCase):
    async def tries(self, answers, **options):
        """Call through retry_with_backoff; random draws give the middle of their range.
        Returns (calls, waits, ranges drawn from)."""
        call = AsyncMock(side_effect=answers)
        with patch.object(http_client.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
             patch.object(http_client.random, "uniform", side_effect=lambda low, high: (low + high) / 2) as uniform:
            try:
                await retry_with_backoff(call, **options)
            except httpx.HTTPError:
                pass
        return call.await_count, [c.args[0] for c in sleep.await_args_list], [c.args for c in uniform.call_args_list]

    async def test_each_wait_is_random_under_a_ceiling_that_doubles(self):
        calls, waits, ranges = await self.tries([failing(503)] * 5)
        self.assertEqual(ranges, [(0, 1), (0, 2), (0, 4), (0, 8)])
        self.assertEqual((calls, waits), (5, [0.5, 1, 2, 4]))

    async def test_a_system_that_says_how_long_to_wait_is_waited_for(self):
        soon = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=7), usegmt=True)
        calls, waits, ranges = await self.tries([failing(429, "3"), failing(503, soon), "answer"])
        self.assertEqual((calls, waits[0], ranges), (3, 3, []))
        self.assertAlmostEqual(waits[1], 7, delta=1.5)  # an HTTP date: until then

    async def test_a_retry_after_that_cannot_be_read_falls_back_to_a_random_wait(self):
        for value in ("soon", "-5", "", "1e3"):
            with self.subTest(value=value):
                calls, waits, _ = await self.tries([failing(429, value), "answer"])
                self.assertEqual((calls, waits), (2, [0.5]))

    async def test_it_never_waits_more_than_20_seconds_in_all(self):
        calls, waits, _ = await self.tries([failing(429, "10")] * 5)
        self.assertEqual((calls, waits), (3, [10, 10]))  # a third wait would pass 20 s
        calls, waits, _ = await self.tries([failing(503, "120")] * 5)
        self.assertEqual((calls, waits), (1, []))  # asked for more than it may wait: stop now

    async def test_the_last_error_is_what_the_caller_sees(self):
        error = failing(503, "120")
        with self.assertRaises(httpx.HTTPStatusError) as raised:
            await retry_with_backoff(AsyncMock(side_effect=[error]))
        self.assertIs(raised.exception, error)


class RecordingPace:
    """A vendor's pace that records each turn and each hold; `busy` refuses every turn."""

    def __init__(self, busy=None):
        self.turns, self.holds, self.busy = 0, [], busy

    @asynccontextmanager
    async def turn(self, timeout):
        if self.busy is not None:
            raise self.busy
        self.turns += 1
        yield SimpleNamespace(hold=self._hold)

    async def _hold(self, seconds):
        self.holds.append(seconds)


class VendorBusy(VendorUnavailable, ProviderBusy):
    pass


class PacedCallTests(unittest.IsolatedAsyncioTestCase):
    """A vendor whose calls are paced (OpenDental): each request in its turn; 429 is no outage."""

    async def asyncTearDown(self):
        await http_client.close_shared_client()

    def serve(self, *answers):
        """The shared client, answering in turn; returns the requests it got."""
        sent, answers = [], list(answers)

        def answer(request):
            sent.append(request)
            return answers.pop(0)
        client = http_client._new_client(transport=httpx.MockTransport(answer))
        patcher = patch.object(http_client, "_new_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        return sent

    async def call(self, pace, *, method="POST", busy=VendorBusy, breaker=None):
        errors = ProviderErrors(name="Vendor", unavailable=VendorUnavailable, busy=busy)
        with patch.object(http_client.asyncio, "sleep", new_callable=AsyncMock):
            return await call_provider(method=method, url="https://provider.invalid/appointments", headers={},
                                       breaker=breaker or CircuitBreaker(max_failures=1, name="test"),
                                       errors=errors, pace=pace)

    async def test_each_try_of_a_read_waits_for_its_own_turn(self):
        self.serve(httpx.Response(503), httpx.Response(200, json={"ok": True}))
        pace = RecordingPace()
        self.assertEqual(await self.call(pace, method="GET"), {"ok": True})
        self.assertEqual(pace.turns, 2)

    async def test_slow_down_holds_every_caller_as_long_as_asked_and_is_no_outage(self):
        self.serve(httpx.Response(429, headers={"Retry-After": "7"}))
        pace, breaker = RecordingPace(), CircuitBreaker(max_failures=1, name="test")
        with self.assertRaises(VendorBusy) as raised:
            await self.call(pace, breaker=breaker)
        self.assertEqual(pace.holds, [7.0])
        self.assertEqual(raised.exception.retry_after, 7.0)
        self.assertIsInstance(raised.exception, RequestNotSent)  # it was turned away, not done
        self.assertTrue(breaker.is_closed)  # one failure would have opened it
        self.assertEqual(breaker.failure_count, 0)

    async def test_slow_down_without_saying_how_long_holds_a_few_seconds(self):
        self.serve(httpx.Response(429))
        pace = RecordingPace()
        with self.assertRaises(VendorBusy) as raised:
            await self.call(pace)
        self.assertEqual(pace.holds, [http_client.SLOW_DOWN_SECONDS])
        self.assertIsNone(raised.exception.retry_after)

    async def test_a_read_still_turned_away_after_its_tries_is_busy_not_down(self):
        self.serve(*[httpx.Response(429, headers={"Retry-After": "2"})] * 5)
        pace, breaker = RecordingPace(), CircuitBreaker(max_failures=1, name="test")
        with self.assertRaises(VendorBusy):
            await self.call(pace, method="GET", breaker=breaker)
        self.assertEqual((pace.turns, len(pace.holds)), (5, 5))
        self.assertTrue(breaker.is_closed)

    async def test_no_turn_in_time_sends_nothing_and_says_nothing_about_the_system(self):
        sent = self.serve()
        breaker = CircuitBreaker(max_failures=1, name="test")
        with self.assertRaises(VendorBusy) as raised:
            await self.call(RecordingPace(busy=PaceBusy("No free turn in time")), breaker=breaker)
        self.assertEqual(sent, [])
        self.assertIsNone(raised.exception.retry_after)
        self.assertEqual((breaker.is_closed, breaker.failure_count), (True, 0))

    async def test_a_hold_already_asked_for_is_passed_on(self):
        self.serve()
        with self.assertRaises(VendorBusy) as raised:
            await self.call(RecordingPace(busy=PaceBusy("Asked to wait", retry_after=12.0)))
        self.assertEqual(raised.exception.retry_after, 12.0)

    async def test_a_vendor_that_is_not_paced_keeps_429_as_unavailable(self):
        self.serve(httpx.Response(429, headers={"Retry-After": "7"}))
        breaker = CircuitBreaker(max_failures=1, name="test")
        with self.assertRaises(VendorUnavailable) as raised:
            await self.call(None, busy=None, breaker=breaker)
        self.assertNotIsInstance(raised.exception, ProviderBusy)
        self.assertTrue(breaker.is_open)  # as before: GoHighLevel's 429 is unchanged


if __name__ == "__main__":
    unittest.main()
