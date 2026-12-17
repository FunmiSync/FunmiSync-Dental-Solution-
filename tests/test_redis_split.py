"""FumiSync's two Redis servers (owner, 2026-12-17): app/infrastructure/queue.py.

The ops server keeps what must not be lost (job queues, pacing, rate limits, sign-in attempts) and
evicts nothing. The cache server keeps what can be built again (page caches, the dental systems'
sign-in token, live screen updates) and drops entries when full. These tests check which server
each piece of data goes to, that one REDIS_URL alone still works as before, and that the cache
server being down never makes FumiSync unready. A full cache server is tested on a real one in
test_real_services.py.
"""
import ast
import asyncio
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from redis.exceptions import ConnectionError as RedisConnectionError

from runtime_support import configure_test_environment
configure_test_environment()

from app.controllers import health
from app.infrastructure import queue

ROOT = Path(__file__).resolve().parent.parent

# What can be built again: page caches, the dental systems' sign-in token, the screens' live updates
# (their publisher and listeners must share one server).
ON_THE_CACHE_SERVER = ("app/infrastructure/cache/", "app/services/sync_log_events.py",
                       "app/controllers/sync_logs/streaming.py", "app/integrations/practice/nexhealth/client.py")
# Where the two clients are made, and the readiness check that asks both.
USES_BOTH = {"app/infrastructure/queue.py", "app/controllers/health.py"}

WHERE = """
import json
from app.infrastructure import owed_invalidations, queue

def where(client):
    kwargs = client.connection_pool.connection_kwargs
    return [kwargs.get("host"), kwargs.get("port"), kwargs.get("db")]

ledger = owed_invalidations.LEDGER
print(json.dumps({"ops": where(queue.ops_redis), "cache": where(queue.cache_redis),
                  "jobs": where(queue.queue_redis), "one_client": queue.cache_redis is queue.ops_redis,
                  "owed_noted_on": where(ledger) if ledger is not None else None}))
"""


def clients_made_with(**settings) -> dict:
    """Where the clients point, in a process of their own started with these settings. Making
    a client connects to nothing, so no server is needed."""
    env = dict(os.environ)
    for name, value in settings.items():
        env[name] = env[name.lower()] = value
    done = subprocess.run([sys.executable, "-c", WHERE], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=60)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


class WhichServerTests(unittest.TestCase):
    def test_without_a_cache_url_everything_stays_on_the_one_server(self):
        for empty in ("", "   "):
            with self.subTest(cache_url=repr(empty)):
                found = clients_made_with(REDIS_URL="redis://ops.invalid:6379/0", REDIS_CACHE_URL=empty)
                self.assertTrue(found["one_client"])
                self.assertEqual(found["ops"], ["ops.invalid", 6379, 0])
                self.assertEqual(found["jobs"], ["ops.invalid", 6379, 0])
                # What the cache was not told cannot be noted on the server that was out of reach.
                self.assertIsNone(found["owed_noted_on"])

    def test_with_a_cache_url_only_the_cache_moves(self):
        found = clients_made_with(REDIS_URL="redis://ops.invalid:6379/0", REDIS_CACHE_URL="redis://cache.invalid:6380/0")
        self.assertFalse(found["one_client"])
        self.assertEqual(found["cache"], ["cache.invalid", 6380, 0])
        # The job queues and everything else that must not be lost stay where they were.
        self.assertEqual(found["ops"], ["ops.invalid", 6379, 0])
        self.assertEqual(found["jobs"], ["ops.invalid", 6379, 0])
        # And what the cache server was not told while out of reach is noted on the other one.
        self.assertEqual(found["owed_noted_on"], ["ops.invalid", 6379, 0])


class PlacementTests(unittest.TestCase):
    def users(self) -> dict[str, set[str]]:
        found = {}
        for path in sorted((ROOT / "app").rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            clients = {alias.name for node in ast.walk(ast.parse(path.read_text()))
                       if isinstance(node, ast.ImportFrom) and node.module == "app.infrastructure.queue"
                       for alias in node.names} & {"ops_redis", "cache_redis"}
            if clients and name not in USES_BOTH:
                found[name] = clients
        return found

    def test_each_module_uses_the_server_its_data_belongs_on(self):
        # A cache on the ops server fills a server that evicts nothing; a job, a pace or a limit on
        # the cache server can be dropped when it is full. A new cache module is added to the list.
        for name, clients in self.users().items():
            expected = "cache_redis" if name.startswith(ON_THE_CACHE_SERVER) else "ops_redis"
            self.assertEqual(clients, {expected}, name)

    def test_the_list_names_modules_that_still_use_the_cache_server(self):
        users = self.users()
        for listed in ON_THE_CACHE_SERVER:
            self.assertTrue(any(name.startswith(listed) for name in users), listed)

    def test_the_old_shared_client_is_gone(self):
        self.assertFalse(hasattr(queue, "async_redis"))


def server(up: bool):
    ping = AsyncMock(return_value=True) if up else AsyncMock(side_effect=RedisConnectionError("down"))
    return SimpleNamespace(ping=ping)


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def ready(self, *, ops: bool, cache: bool) -> tuple[int, dict]:
        with patch.object(health, "ping_db", AsyncMock(return_value=(True, None))), \
             patch.object(health, "ops_redis", server(ops)), patch.object(health, "cache_redis", server(cache)):
            response = await health.readiness()
        return response.status_code, json.loads(response.body)

    async def test_both_up_is_ready(self):
        self.assertEqual(await self.ready(ops=True, cache=True),
                         (200, {"status": "ready", "database": True, "redis": True, "cache_redis": True}))

    async def test_the_cache_server_down_is_reported_but_still_ready(self):
        # Pages are read from the database meanwhile: Render must not restart the API for it.
        self.assertEqual(await self.ready(ops=True, cache=False),
                         (200, {"status": "ready", "database": True, "redis": True, "cache_redis": False}))

    async def test_the_ops_server_down_is_not_ready(self):
        self.assertEqual(await self.ready(ops=False, cache=True),
                         (503, {"status": "unavailable", "database": True, "redis": False, "cache_redis": True}))

    async def test_the_three_are_asked_at_once(self):
        # Review, 2026-12-17: asked one after the other, the check took as long as all three
        # together. Here each answers only once all three are waiting: in turn, none ever would.
        together = asyncio.Barrier(3)

        async def database(**_):
            await together.wait()
            return True, None

        async def ping():
            await together.wait()
            return True
        with patch.object(health, "ping_db", database), patch.object(health, "ops_redis", SimpleNamespace(ping=ping)), \
                patch.object(health, "cache_redis", SimpleNamespace(ping=ping)):
            response = await asyncio.wait_for(health.readiness(), timeout=5)
        self.assertEqual(response.status_code, 200)

    async def test_a_cache_server_that_does_not_answer_is_waited_for_less_than_the_ops_server(self):
        self.assertLess(health.OPTIONAL_WITHIN, health.NEEDED_WITHIN)
        waited = {}

        def server_that_hangs(name):
            async def ping():
                started = asyncio.get_running_loop().time()
                try:
                    await asyncio.sleep(3600)
                finally:
                    waited[name] = asyncio.get_running_loop().time() - started
            return SimpleNamespace(ping=ping)
        with patch.object(health, "ping_db", AsyncMock(return_value=(True, None))), \
                patch.object(health, "ops_redis", server_that_hangs("ops")), \
                patch.object(health, "cache_redis", server_that_hangs("cache")), \
                patch.object(health, "NEEDED_WITHIN", 0.2), patch.object(health, "OPTIONAL_WITHIN", 0.05):
            response = await health.readiness()
        self.assertEqual((response.status_code, json.loads(response.body)["cache_redis"]), (503, False))
        self.assertLess(waited["cache"], waited["ops"])  # each its own wait, not one after the other


class DisconnectTests(unittest.IsolatedAsyncioTestCase):
    """A worker job's event loop closes after it: both clients drop the connections bound to it."""

    @staticmethod
    def client():
        return SimpleNamespace(connection_pool=SimpleNamespace(disconnect=AsyncMock()))

    async def test_two_servers_are_both_disconnected(self):
        ops, cache = self.client(), self.client()
        with patch.object(queue, "ops_redis", ops), patch.object(queue, "cache_redis", cache):
            await queue.disconnect_app_redis()
        ops.connection_pool.disconnect.assert_awaited_once()
        cache.connection_pool.disconnect.assert_awaited_once()

    async def test_one_server_is_disconnected_once(self):
        shared = self.client()
        with patch.object(queue, "ops_redis", shared), patch.object(queue, "cache_redis", shared):
            await queue.disconnect_app_redis()
        shared.connection_pool.disconnect.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
