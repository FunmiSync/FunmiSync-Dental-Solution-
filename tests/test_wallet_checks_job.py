"""The wallets' job as the queue runs it (review, 2026-12-17): a real RQ worker, in this process,
on a Redis of its own (fakeredis). The job logged that it could not settle the top-ups and answered
{"status": "settled"}, so the queue kept it as finished while no top-up was being added or closed.
Its failure now reaches the queue, which keeps the job among its failed ones (for a day:
line_queue._ring_stuck).

Apart from tests/test_stuck_operations.py, whose guard lets no Redis command through, a fake
server's included.
"""
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from runtime_support import configure_test_environment
configure_test_environment()

from app.infrastructure import line_queue
from app.infrastructure.workers import appointments as sweep_worker, stuck_actions
from app.services import reconciliation_service as reconciliation
from app.services.billing import top_up_confirmation

try:
    import fakeredis
except ImportError:
    fakeredis = None


@unittest.skipIf(fakeredis is None, "needs pip install fakeredis")
class WalletChecksOnTheQueueTests(unittest.TestCase):
    def run_on_the_queue(self, top_ups):
        from rq import Queue, SimpleWorker
        db = SimpleNamespace(rollback=AsyncMock())

        @asynccontextmanager
        async def session():
            yield db

        @asynccontextmanager
        async def checks(_db):
            yield SimpleNamespace(payments=None)
        queue = Queue("appointments", connection=fakeredis.FakeStrictRedis())
        with patch.object(stuck_actions, "worker_session", session), \
                patch.object(stuck_actions, "provider_checks", checks), \
                patch.object(reconciliation, "auto_resolve", AsyncMock(return_value=[])), \
                patch.object(top_up_confirmation, "settle", top_ups), \
                patch.object(sweep_worker.http_client, "close_shared_client", AsyncMock()), \
                patch.object(sweep_worker, "disconnect_app_redis", AsyncMock()):
            job = queue.enqueue(line_queue.WALLET_CHECKS_JOB, job_timeout=60, result_ttl=60, failure_ttl=24 * 60 * 60)
            SimpleWorker([queue], connection=queue.connection).work(burst=True, logging_level="CRITICAL")
        return queue, job, db

    def test_top_ups_that_could_not_be_settled_leave_a_failed_job(self):
        with self.assertLogs("app.infrastructure.workers.stuck_actions", "ERROR"):
            queue, job, db = self.run_on_the_queue(AsyncMock(side_effect=RuntimeError("database gone")))
        self.assertEqual(job.get_status(refresh=True).value, "failed")  # was "finished"
        self.assertEqual(queue.failed_job_registry.get_job_ids(), [job.id])  # kept there for a day
        self.assertIn("database gone", job.latest_result().exc_string)
        db.rollback.assert_awaited_once()

    def test_settled_top_ups_leave_a_finished_job_with_what_they_came_to(self):
        queue, job, _ = self.run_on_the_queue(AsyncMock(return_value={"added": 1}))
        self.assertEqual(job.get_status(refresh=True).value, "finished")
        self.assertEqual(job.latest_result().return_value, {"status": "settled", "top-up added": 1})
        self.assertEqual(queue.failed_job_registry.count, 0)


if __name__ == "__main__":
    unittest.main()
