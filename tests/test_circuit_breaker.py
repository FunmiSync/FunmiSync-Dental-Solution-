"""A circuit breaker recovers from every way a trial call can end.

After too many failures the breaker opens and refuses calls. When the wait is over it lets one
trial call through (half-open) and waits for its report: success closes the breaker, failure
opens it again. A trial call that never reports keeps that single slot taken, and every later
call is refused until the process restarts. So each way a call can end must report or free it:
a reply that is not JSON is a failure; a cancelled call, or an error in our own code, frees the
slot without counting for or against the provider.
"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

import httpx

from app.infrastructure.circuit_breaker import CircuitBreaker, CircuitBreakerState
from app.infrastructure.http_client import call_provider
from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.config import ToroforgeConfig
from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError, ToroForgeValidationError
from app.integrations.practice.opendental.client import OPENDENTAL_ERRORS

OPEN, HALF_OPEN, CLOSED = CircuitBreakerState.OPEN, CircuitBreakerState.HALF_OPEN, CircuitBreakerState.CLOSED

_guard = None


def setUpModule():
    global _guard
    _guard = guarded_local_services()
    _guard.__enter__()


def tearDownModule():
    _guard.__exit__(None, None, None)


def breaker_ready_to_probe() -> CircuitBreaker:
    """Opened by a failure, with its wait already over: the next call is the trial call."""
    breaker = CircuitBreaker(max_failures=1, reset_timeout=0, half_open_max_calls=1, name="test")
    breaker.on_failure()
    return breaker


def reply(body="{}", status=200):
    return httpx.Response(status, content=body.encode(), request=httpx.Request("POST", "https://provider.test/x"))


class ToroForgeTrialCallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = ToroforgeConfig(network="test", base_url="https://toroforge.test", connectw_url="", payment_url="",
                                 deployer_url="", admin="admin", adminpwd="pwd", timeout_seconds=1.0)
        self.breaker = breaker_ready_to_probe()
        self.client = ToroForgeClient(config, breaker=self.breaker)
        self.addAsyncCleanup(self.client.aclose)

    async def write(self, answer):
        with patch.object(self.client.client, "request", AsyncMock(side_effect=[answer])):
            return await self.client.call_write(method="POST", path="/keystore", op="createkey", params=[])

    async def test_a_reply_that_is_not_json_counts_as_a_failure_and_frees_the_slot(self):
        with self.assertRaises(ToroForgeValidationError):
            await self.write(reply("<html>Bad gateway</html>"))
        self.assertEqual((self.breaker.state, self.breaker.half_open_in_flight), (OPEN, 0))
        self.assertEqual(await self.write(reply('{"result": true}')), {"result": True})  # the next trial goes
        self.assertEqual(self.breaker.state, CLOSED)

    async def test_a_cancelled_trial_call_frees_the_slot_without_a_verdict(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.write(asyncio.CancelledError())
        self.assertEqual((self.breaker.state, self.breaker.half_open_in_flight), (HALF_OPEN, 0))
        self.assertEqual(await self.write(reply('{"result": true}')), {"result": True})
        self.assertEqual(self.breaker.state, CLOSED)

    async def test_the_json_body_request_frees_the_slot_too(self):
        for answer, error, state in ((reply("not json"), ToroForgeValidationError, OPEN),
                                     (asyncio.CancelledError(), asyncio.CancelledError, HALF_OPEN)):
            with self.subTest(error=error.__name__):
                self.breaker = breaker_ready_to_probe()
                self.client.breaker = self.breaker
                with patch.object(self.client.client, "request", AsyncMock(side_effect=[answer])), \
                        self.assertRaises(error):
                    await self.client.request_json(method="POST", path="/fund", json_body={})
                self.assertEqual((self.breaker.state, self.breaker.half_open_in_flight), (state, 0))

    async def test_while_the_trial_call_is_out_other_calls_wait(self):
        # The slot is held while the trial is under way: only its report or its end frees it.
        self.assertTrue(self.breaker.allow_request())
        with self.assertRaises(ToroForgeNotReachedError):
            await self.write(reply())


class SharedClientTrialCallTests(unittest.IsolatedAsyncioTestCase):
    """OpenDental and GoHighLevel calls go through call_provider."""

    async def post(self, breaker, answer):
        with patch("app.infrastructure.http_client.shared_client") as client:
            client.return_value.request = AsyncMock(side_effect=[answer])
            return await call_provider(method="POST", url="https://opendental.test/appointments", headers={},
                                       breaker=breaker, errors=OPENDENTAL_ERRORS)

    async def test_a_cancelled_trial_call_frees_the_slot_without_a_verdict(self):
        breaker = breaker_ready_to_probe()
        with self.assertRaises(asyncio.CancelledError):
            await self.post(breaker, asyncio.CancelledError())
        self.assertEqual((breaker.state, breaker.half_open_in_flight), (HALF_OPEN, 0))
        self.assertEqual(await self.post(breaker, reply('{"AptNum": 1}')), {"AptNum": 1})
        self.assertEqual(breaker.state, CLOSED)

    async def test_an_error_in_our_own_code_frees_the_slot(self):
        breaker = breaker_ready_to_probe()
        with self.assertRaises(RuntimeError):
            await self.post(breaker, RuntimeError("a bug of ours, not the provider's"))
        self.assertEqual((breaker.state, breaker.half_open_in_flight), (HALF_OPEN, 0))


class BreakerCallTests(unittest.TestCase):
    def test_a_call_reports_once(self):
        from app.infrastructure.circuit_breaker import BreakerCall
        breaker = CircuitBreaker(max_failures=2, name="test")
        with BreakerCall(breaker) as call:
            call.failure()
            call.failure()  # a second report of the same call is ignored
        self.assertEqual((breaker.state, breaker.failure_count), (CLOSED, 1))

    def test_freeing_the_slot_needs_a_trial_in_flight(self):
        breaker = CircuitBreaker(name="test")
        breaker.abandon()  # closed: nothing to free, nothing counted
        self.assertEqual((breaker.state, breaker.half_open_in_flight, breaker.failure_count), (CLOSED, 0, 0))


if __name__ == "__main__":
    unittest.main()
