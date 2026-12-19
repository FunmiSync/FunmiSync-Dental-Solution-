"""The doorbell for clinic lines: queue a job that works through one clinic's CRM events.

This is the only module that queues the line's jobs, the two email jobs (clinic alerts; account
and team emails), the two stuck-action jobs (dental systems and CRMs; wallets), the eligibility
checks' job, the jobs that stop a switched-off clinic's dental system sending its changes and
start it again once the clinic is switched back on, and the job that starts a new clinic (its keys
tested, then its first load). The job is named by its dotted
path, so code that rings the bell (the webhook, the line service) never imports the
worker. The events themselves are safe in Postgres; a job only says "look at clinic X".
"""
import asyncio
import logging
from datetime import datetime
from uuid import UUID

from rq import Retry

from app.infrastructure.queue import account_emails_queue, alert_emails_queue, appointments_queue

logger = logging.getLogger(__name__)

LINE_JOB = "app.infrastructure.workers.appointments.work_through_clinic_job"
SWEEP_JOB = "app.infrastructure.workers.appointments.sweep_job"
EMAIL_JOB = "app.infrastructure.workers.appointments.alert_emails_job"
ACCOUNT_EMAIL_JOB = "app.infrastructure.workers.appointments.account_emails_job"
STOP_CHANGES_JOB = "app.infrastructure.workers.appointments.stop_practice_changes_job"
STOP_CHANGES_TIMEOUT = 2 * 60  # a few calls to the dental system, each waiting its turn
RESEND_CHANGES_JOB = "app.infrastructure.workers.appointments.resend_practice_changes_job"
FIRST_LOAD_JOB = "app.infrastructure.workers.appointments.first_load_job"
# Stuck actions, two jobs apart (workers.stuck_actions): the dental systems' and CRMs', and the
# wallets' (ToroForge's). Each takes new questions for 3 minutes (stuck_actions.BUDGET); this is
# that, and the last question's own timeouts.
STUCK_OPERATIONS_JOB = "app.infrastructure.workers.stuck_actions.stuck_operations_job"
WALLET_CHECKS_JOB = "app.infrastructure.workers.stuck_actions.wallet_checks_job"
STUCK_TIMEOUT = 5 * 60
# Bookings and changes an installed dental system said it did not write, sent again in a job of
# their own (review, 2026-12-16), so a slow dental system never holds the recovery sweep. It
# starts writes for 2 minutes (practice_writes.RESEND_BUDGET); this is that, and the last write's
# own wait.
RESEND_WRITES_JOB = "app.infrastructure.workers.appointments.resend_writes_job"
RESEND_WRITES_TIMEOUT = 5 * 60
# The eligibility checks that are due (workers.eligibility): the job starts new ones for a minute
# (eligibility.BUDGET); this is that, the last one's reads of the dental system, the two minutes
# its insurer may take to answer, and then the short turn of writes to the dental systems
# (eligibility.WRITE_BUDGET) with the last write's own wait.
ELIGIBILITY_JOB = "app.infrastructure.workers.eligibility.eligibility_checks_job"
ELIGIBILITY_TIMEOUT = 6 * 60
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


async def ring_account_emails() -> None:
    """Queue the job that sends waiting account and team emails (sign-up codes, invites). Called
    after the commit that saved them. Best effort: if Redis fails, the emails wait in Postgres and
    the recovery sweep rings the job within SWEEP_EVERY."""
    try:
        await asyncio.to_thread(account_emails_queue.enqueue, ACCOUNT_EMAIL_JOB, job_timeout=EMAIL_TIMEOUT,
                                result_ttl=SWEEP_EVERY, failure_ttl=24 * 60 * 60)
    except Exception:
        logger.exception("Could not queue the account-email job")


async def ring_stop_practice_changes(clinic_id: UUID) -> None:
    """Queue the job that tells a switched-off clinic's dental system to stop sending its changes,
    at once. Best effort: if Redis fails, the recovery sweep stops it within SWEEP_EVERY."""
    try:
        await asyncio.to_thread(appointments_queue.enqueue, STOP_CHANGES_JOB, clinic_id,
                                job_timeout=STOP_CHANGES_TIMEOUT, retry=Retry(**JOB_RETRY),
                                result_ttl=SWEEP_EVERY, failure_ttl=24 * 60 * 60)
    except Exception:
        logger.exception("Could not queue the job that stops the dental system's changes",
                         extra={"clinic_id": str(clinic_id)})


async def ring_resend_practice_changes(clinic_id: UUID) -> None:
    """Queue the job that tells a clinic's dental system, once the clinic is switched back on, to
    send again every change since it was switched off (clinic_switch_on). Best effort: if Redis
    fails, the recovery sweep does it within SWEEP_EVERY."""
    try:
        await asyncio.to_thread(appointments_queue.enqueue, RESEND_CHANGES_JOB, clinic_id,
                                job_timeout=STOP_CHANGES_TIMEOUT, retry=Retry(**JOB_RETRY),
                                result_ttl=SWEEP_EVERY, failure_ttl=24 * 60 * 60)
    except Exception:
        logger.exception("Could not queue the job that has the dental system send its changes again",
                         extra={"clinic_id": str(clinic_id)})


async def ring_first_load(clinic_id: UUID) -> None:
    """Queue the job that takes a clinic's start a step further: its keys tested, its appointments
    read. Best effort: if Redis fails, the clinic's row waits in Postgres and the recovery sweep
    rings the job within SWEEP_EVERY."""
    try:
        # Reading 60 days of appointments takes many calls, each waiting its turn behind live work.
        await asyncio.to_thread(appointments_queue.enqueue, FIRST_LOAD_JOB, clinic_id, job_timeout=JOB_TIMEOUT,
                                result_ttl=SWEEP_EVERY, failure_ttl=24 * 60 * 60)
    except Exception:
        logger.exception("Could not queue the clinic's first-load job", extra={"clinic_id": str(clinic_id)})


async def ring_stuck_operations() -> None:
    """Queue the job that settles the dental systems' and CRMs' stuck actions from them (the
    recovery sweep rings it). Best effort: the next sweep rings it again."""
    await _ring_stuck(STUCK_OPERATIONS_JOB, "Could not queue the stuck operations job")


async def ring_wallet_checks() -> None:
    """Queue the job that settles the wallets' stuck actions from ToroForge: funding starts and
    top-ups nobody finished paying (the recovery sweep rings it). Best effort: the next sweep rings
    it again."""
    await _ring_stuck(WALLET_CHECKS_JOB, "Could not queue the wallet checks job")


async def ring_resend_writes() -> None:
    """Queue the job that sends again what the installed dental systems did not write (the
    recovery sweep rings it while one is due). Best effort: the next sweep rings it again."""
    await _ring_stuck(RESEND_WRITES_JOB, "Could not queue the job that sends unwritten changes again",
                      timeout=RESEND_WRITES_TIMEOUT)


async def ring_eligibility_checks() -> None:
    """Queue the job that asks the insurers the eligibility checks that are due. Called after the
    commit that saved a person's check, and by the recovery sweep while any is due. Best effort:
    if Redis fails, the checks wait in Postgres and the next sweep rings again."""
    await _ring_stuck(ELIGIBILITY_JOB, "Could not queue the eligibility checks job", timeout=ELIGIBILITY_TIMEOUT)


async def _ring_stuck(job: str, trouble: str, *, timeout: int = STUCK_TIMEOUT) -> None:
    try:
        await asyncio.to_thread(appointments_queue.enqueue, job, job_timeout=timeout,
                                result_ttl=SWEEP_EVERY, failure_ttl=24 * 60 * 60)
    except Exception:
        logger.exception(trouble)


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
