"""The RQ job that works through one clinic's line of CRM events.

Only what a job needs lives here: its own event loop and database session, the clinic's
lock, and ringing the doorbell again when more is waiting. Which event goes next and what
each outcome means is app.services.clinic_line.

Several workers can serve different clinics at once, but never the same clinic: a job
that finds the clinic busy just leaves, because the job holding it reaches its events too.
"""
import asyncio
from datetime import datetime, timezone
from uuid import UUID

from app.infrastructure import line_queue
from app.infrastructure.clinic_lock import ClinicBusyError, clinic_sync_lock
from app.infrastructure import http_client
from app.infrastructure.database import worker_session
from app.infrastructure.queue import async_redis
from app.services import alert_emails, clinic_line

MAX_ROUNDS = 5  # turns one job takes before going to the back of the queue


def work_through_clinic_job(clinic_id: UUID):
    """The job line_queue.LINE_JOB names."""
    return asyncio.run(_run_job(work_through_clinic(clinic_id)))


def sweep_job():
    """The job line_queue.SWEEP_JOB names: ring every clinic with work due now, the safety
    net for a lost job. The worker queues it on a schedule (workers.line_worker)."""
    return asyncio.run(_run_job(sweep()))


async def sweep() -> dict:
    async with worker_session() as db:
        woken = await clinic_line.wake_waiting_clinics(db)
        emails_due = await alert_emails.any_due(db)
    if emails_due:  # retries that came due, or a ring Redis lost
        await line_queue.ring_alert_emails()
    return {"status": "swept", "woken": len(woken)}


def alert_emails_job():
    """The job line_queue.EMAIL_JOB names: send the alert emails that are due."""
    return asyncio.run(_run_job(send_alert_emails()))


async def send_alert_emails() -> dict:
    async with worker_session() as db:
        result = await alert_emails.send_due(db)
    if result["more_due"]:
        await line_queue.ring_alert_emails()  # behind whatever else is waiting
    return result


def process_crm_load_job(clinic_id: UUID, crm_type: str | None = None, payload: dict | None = None,
                         sync_log_id: UUID | None = None):
    """Jobs queued before the line existed still name this function. Their events were
    saved as queued, so they are in the line already: the job only wakes the clinic."""
    return work_through_clinic_job(clinic_id)


async def _run_job(work):
    try:
        return await work
    finally:
        # asyncio.run closes this loop after the job; drop the connections bound to it (the
        # outside systems' client, Redis) so a worker that runs several jobs in one process
        # never reuses a dead socket.
        await http_client.close_shared_client()
        await async_redis.connection_pool.disconnect()


async def work_through_clinic(clinic_id: UUID, *, batch_size: int = clinic_line.BATCH_SIZE) -> dict:
    async with worker_session() as db:
        handled = 0
        for _ in range(MAX_ROUNDS):
            try:
                async with clinic_sync_lock(db, clinic_id):
                    turn = await clinic_line.take_turn(db, clinic_id, batch_size=batch_size)
            except ClinicBusyError:
                # Another worker is on this clinic and will reach our event as well.
                return {"status": "busy", "handled": handled}
            handled += turn.handled
            if turn.more_ready:
                break
            # The lock is free again. An event that arrived while we held it found the
            # clinic busy and was left to us, so look once more before leaving.
            clinic = await clinic_line.load_clinic(db, clinic_id)
            if clinic is None or await clinic_line.ready_event(db, clinic, datetime.now(timezone.utc)) is None:
                if turn.wake_at is not None:
                    await line_queue.wake_clinic(clinic_id, at=turn.wake_at)
                return {"status": "done", "handled": handled}
        # More is ready: queue another job behind the other clinics' jobs.
        await line_queue.wake_clinic(clinic_id)
        return {"status": "more waiting", "handled": handled}
