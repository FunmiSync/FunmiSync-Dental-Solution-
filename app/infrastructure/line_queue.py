"""The doorbell for clinic lines: queue a job that works through one clinic's CRM events.

This is the only module that queues the line's jobs, and the alert-email job. The job is named by its dotted
path, so code that rings the bell (the webhook, the line service) never imports the
worker. The events themselves are safe in Postgres; a job only says "look at clinic X".
"""
import asyncio
import logging
from datetime import datetime
from uuid import UUID

from rq import Retry

from app.infrastructure.queue import alert_emails_queue, appointments_queue

logger = logging.getLogger(__name__)

LINE_JOB = "app.infrastructure.workers.appointments.work_through_clinic_job"
SWEEP_JOB = "app.infrastructure.workers.appointments.sweep_job"
EMAIL_JOB = "app.infrastructure.workers.appointments.alert_emails_job"
EMAIL_TIMEOUT = 10 * 60  # a batch of emails, each up to 15 seconds on a slow email server
JOB_RETRY = {"max": 3, "interval": [30, 60, 120]}  # only used when a worker dies mid-job
# RQ stops a job after 3 minutes by default; a full turn (many events, a few calls to the
# dental system each) can take longer.
JOB_TIMEOUT = 15 * 60
# The recovery sweep: how often the workers ring every clinic with work due (all workers
# together, not each), and the Redis key that says one was queued recently.
SWEEP_EVERY = 5 * 60
SWEEP_KEY = "clinic_lines:sweep_queued"
SWEEP_TIMEOUT = 2 * 60


async def queue_clinic(clinic_id: UUID, *, at: datetime | None = None, job_id: str | None = None) -> str:
    """Queue a job for the clinic's line, now or at a set time; returns the job id.

    A set time needs the worker's scheduler (python -m app.infrastructure.workers starts it).
    Raises when Redis fails."""
    options = {"retry": Retry(**JOB_RETRY), "job_timeout": JOB_TIMEOUT}
    if job_id:
        options["job_id"] = job_id
    # RQ's Redis client is synchronous; keep it off the event loop.
    if at is None:
        job = await asyncio.to_thread(appointments_queue.enqueue, LINE_JOB, clinic_id, **options)
    else:
        job = await asyncio.to_thread(appointments_queue.enqueue_at, at, LINE_JOB, clinic_id, **options)
    return job.id


async def wake_clinic(clinic_id: UUID, *, at: datetime | None = None) -> None:
    """Best effort: if Redis fails, the events wait in Postgres for the next webhook or
    the recovery sweep to ring again."""
    try:
        await queue_clinic(clinic_id, at=at)
    except Exception:
        logger.exception("Could not queue a job for the clinic's line", extra={"clinic_id": str(clinic_id)})


async def ring_alert_emails() -> None:
    """Queue the job that sends waiting alert emails. Best effort: if Redis fails, the emails
    wait in Postgres and the recovery sweep rings the job within SWEEP_EVERY."""
    try:
        await asyncio.to_thread(alert_emails_queue.enqueue, EMAIL_JOB, job_timeout=EMAIL_TIMEOUT,
                                result_ttl=SWEEP_EVERY, failure_ttl=24 * 60 * 60)
    except Exception:
        logger.exception("Could not queue the alert-email job")


def queue_sweep() -> bool:
    """Queue the recovery sweep, unless any worker queued one in the last SWEEP_EVERY.

    Called by the worker itself (workers.line_worker), so it is synchronous. Never raises:
    a sweep that cannot be queued now is queued at the worker's next check. Returns whether
    one was queued."""
    connection = appointments_queue.connection
    try:
        # A few seconds short of the interval, so the key has expired by the next check.
        if not connection.set(SWEEP_KEY, "1", nx=True, ex=SWEEP_EVERY - 30):
            return False
    except Exception:
        logger.exception("Could not check whether the recovery sweep is due")
        return False
    try:
        appointments_queue.enqueue(SWEEP_JOB, job_timeout=SWEEP_TIMEOUT, result_ttl=SWEEP_EVERY,
                                   failure_ttl=24 * 60 * 60)
    except Exception:
        logger.exception("Could not queue the recovery sweep")
        try:
            connection.delete(SWEEP_KEY)  # so the next check tries again instead of waiting
        except Exception:
            pass
        return False
    return True
