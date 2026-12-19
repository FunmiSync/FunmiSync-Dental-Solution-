"""The RQ job that works through one clinic's line of CRM events.

Only what a job needs lives here: its own event loop and database session, the clinic's
lock, and ringing the doorbell again when more is waiting. Which event goes next and what
each outcome means is app.services.clinic_line.

Several workers can serve different clinics at once, but never the same clinic: a job
that finds the clinic busy just leaves, because the job holding it reaches its events too.
"""
import asyncio
import logging
from datetime import datetime, timezone
from uuid import UUID

from app.infrastructure import line_queue
from app.infrastructure.clinic_lock import ClinicBusyError, clinic_sync_lock
from app.infrastructure import http_client
from app.infrastructure.database import worker_session
from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.config import get_toroforge_config
from app.infrastructure.providers.toroforge.payment_client import ToroForgePaymentClient
from app.infrastructure.queue import disconnect_app_redis, ops_redis
from app.services import account_emails, alert_emails, clinic_line, first_load, practice_changes, practice_polling, \
    practice_writes, quarantine, signup
from app.services import reconciliation_service as reconciliation
from app.services.billing import project_wallet, top_up_confirmation
from app.services.eligibility import checks as eligibility_checks
from app.services.eligibility import notices as eligibility_notices
from app.services.eligibility import write_back as eligibility_write_back

logger = logging.getLogger(__name__)

MAX_ROUNDS = 5  # turns one job takes before going to the back of the queue
# Set for a day once the project wallet was compared with the balances (_check_project_wallet).
PROJECT_WALLET_CHECKED = "fumisync:project-wallet-checked"
DAY = 24 * 60 * 60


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
        account_emails_due = await account_emails.any_due(db)
    if account_emails_due:  # retries that came due, or a ring Redis lost
        await line_queue.ring_account_emails()
    if emails_due:
        await line_queue.ring_alert_emails()
    await _look_after_dental_changes()
    await _read_installed_changes()
    await _resend_unwritten()
    await _look_after_held_rows()
    await _ring_first_loads()
    await _ring_stuck_actions()
    await _look_after_eligibility()
    await _tell_about_eligibility()
    await _forget_old_account_rows()
    await _check_project_wallet()
    return {"status": "swept", "woken": len(woken)}


async def _ring_first_loads() -> None:
    """New clinics whose keys are due a test (a ring Redis lost, a system that did not answer),
    and first loads being copied, to see whether they are done (first_load.due). Its trouble never
    stops the sweep."""
    try:
        async with worker_session() as db:
            clinic_ids = await first_load.due(db)
        for clinic_id in clinic_ids:
            await line_queue.ring_first_load(clinic_id)
    except Exception:
        logger.exception("Could not ring the clinics' first loads")


async def _ring_stuck_actions() -> None:
    """Outside actions whose outcome is unknown, and top-ups nobody finished paying: settled from
    their providers by their own jobs (workers.stuck_actions), so no command needs running (owner,
    2026-12-09). The dental systems' and CRMs' apart from the wallets' (review, 2026-12-16): each
    job is rung only while it has something stuck that is due a check (reconciliation.due_outcomes).
    Its trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            operations = await reconciliation.any_due(db, reconciliation.OPERATIONS)
            wallets = await reconciliation.any_due(db, reconciliation.FUNDING) or await top_up_confirmation.any_due(db)
        if operations:
            await line_queue.ring_stuck_operations()
        if wallets:
            await line_queue.ring_wallet_checks()
    except Exception:
        logger.exception("Could not look for stuck actions")


async def _look_after_eligibility() -> None:
    """Visits whose one eligibility check has come due get it (eligibility.checks.plan), and the
    job that asks the insurers is rung while any check is due: a new one, a retry that came due,
    or a person's whose ring Redis lost. It is rung too while a day is owed to a dental system
    (eligibility.write_back): the job writes those. Its trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            await eligibility_checks.plan(db)
            due = await eligibility_checks.any_due(db) or await eligibility_write_back.any_due(db)
        if due:
            await line_queue.ring_eligibility_checks()
    except Exception:
        logger.exception("Could not look after the eligibility checks")


async def _tell_about_eligibility() -> None:
    """The bell loses the notices of visits that are no longer coming, and clinics that asked for
    a morning email get theirs on a morning with something to fix (eligibility.notices). Its
    trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            await eligibility_notices.clear_stale(db)
            queued = await eligibility_notices.morning_emails(db)
        if queued:
            await line_queue.ring_account_emails()
    except Exception:
        logger.exception("Could not tell clinics about their eligibility checks")


async def _check_project_wallet() -> None:
    """Once a day: does FumiSync's project wallet hold at least every customer's balance
    (billing.project_wallet)? A shortfall is an error for our team. Done only when ToroForge
    answered: if it did not, the next sweep asks again. Its trouble never stops the sweep."""
    try:
        if await ops_redis.exists(PROJECT_WALLET_CHECKED):
            return
        client = ToroForgeClient(config=get_toroforge_config(), breaker=ToroForgeClient.toroforge_breaker)
        try:
            async with worker_session() as db:
                found = await project_wallet.compare(db, ToroForgePaymentClient(client))
        finally:
            await client.aclose()
        await ops_redis.set(PROJECT_WALLET_CHECKED, "1", ex=DAY)
    except Exception as exc:
        # Only the kind: ToroForge's refusals can repeat the address back.
        logger.warning("Could not compare the project wallet with the balances (%s); the next sweep tries again",
                       type(exc).__name__)
        return
    numbers = {"currency": found.currency, "balances_minor": found.balances_minor,
               "project_minor": found.project_minor, "short_minor": found.short_minor}
    if found.short_minor:
        logger.error("The project wallet holds less than the customers' balances together", extra=numbers)
    else:
        logger.info("The project wallet covers the customers' balances", extra=numbers)


async def _forget_old_account_rows() -> None:
    """Sign-ups never finished, codes long dead, emails long sent: removed, so they are not kept
    for nothing. Its trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            await signup.drop_expired(db)
            await account_emails.drop_old(db)
    except Exception:
        logger.exception("Could not remove old sign-ups, codes and emails")


async def _look_after_dental_changes() -> None:
    """After the lines are rung: what each clinic's dental system sends FumiSync, kept right
    (practice_changes.look_after_changes). Its trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            done = await practice_changes.look_after_changes(db)
        if done["stopped"] or done["checked"]:
            logger.info("Dental-system changes looked after", extra=done)
    except Exception:
        logger.exception("Could not look after the dental systems' changes")


async def _read_installed_changes() -> None:
    """The changes of the dental systems FumiSync reads rather than being sent them (Dentrix,
    Eaglesoft, Dentrix Enterprise: practice_polling). Its trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            done = await practice_polling.read_due(db)
        if done["due"]:
            logger.info("Installed dental systems' changes read", extra=done)
    except Exception:
        logger.exception("Could not read the installed dental systems' changes")


async def _resend_unwritten() -> None:
    """Bookings and changes a dental system said it did not write (Dentrix, Eaglesoft, Dentrix
    Enterprise): the kept answers past their time let go, and the job that sends them again rung
    while one is due. Sending waits on the dental system, so it never runs inside the sweep
    (review, 2026-12-16). Its trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            await practice_writes.let_go_of_old_words(db)
            due = await practice_writes.any_due(db)
        if due:
            await line_queue.ring_resend_writes()
    except Exception:
        logger.exception("Could not look for what the dental systems did not write")


def resend_writes_job():
    """The job line_queue.RESEND_WRITES_JOB names."""
    return asyncio.run(_run_job(resend_writes()))


async def resend_writes() -> dict:
    """Send once more, or report, what the installed dental systems said they did not write
    (practice_writes.resend_due): each clinic in its turn, for RESEND_BUDGET at most."""
    async with worker_session() as db:
        done = await practice_writes.resend_due(db)
    if done["clinics"]:
        logger.info("Unwritten dental-system writes looked after", extra=done)
    return done


async def _look_after_held_rows() -> None:
    """Rows a dental system sent that FumiSync could not read, held for our team: replays settled
    once their changes went through, our team told before one is removed, and removed once kept
    as long as allowed (quarantine.sweep). Its trouble never stops the sweep."""
    try:
        async with worker_session() as db:
            done = await quarantine.sweep(db)
        if any(done.values()):
            logger.info("Held dental-system rows looked after", extra=done)
    except Exception:
        logger.exception("Could not look after the held dental-system rows")


def stop_practice_changes_job(clinic_id: UUID):
    """The job line_queue.STOP_CHANGES_JOB names: a clinic was switched off, so its dental system
    stops sending its changes now (practice_changes.stop_switched_off), not at the next sweep."""
    return asyncio.run(_run_job(stop_practice_changes(clinic_id)))


async def stop_practice_changes(clinic_id: UUID) -> dict:
    async with worker_session() as db:
        stopped = await practice_changes.stop_switched_off(db, clinic_id)
    if stopped is False:
        logger.warning("A switched-off clinic's dental system could not be told to stop; the sweep tries again",
                       extra={"clinic_id": str(clinic_id)})
    return {"status": {None: "nothing to stop", True: "stopped", False: "not stopped"}[stopped]}


def resend_practice_changes_job(clinic_id: UUID):
    """The job line_queue.RESEND_CHANGES_JOB names: a clinic was switched back on within 30 days,
    so its dental system sends again every change since it was switched off
    (practice_changes.connect), now, not at the next sweep."""
    return asyncio.run(_run_job(resend_practice_changes(clinic_id)))


async def resend_practice_changes(clinic_id: UUID) -> dict:
    async with worker_session() as db:
        outcome = await practice_changes.connect(db, clinic_id)
    if outcome is None:
        return {"status": "nothing to do"}
    return {"status": {True: "sending", False: "problem", None: "tried again later"}[outcome.connected]}


def first_load_job(clinic_id: UUID):
    """The job line_queue.FIRST_LOAD_JOB names: a new clinic's start, a step further (its keys
    tested, its coming appointments read, or its first load found done)."""
    return asyncio.run(_run_job(run_first_load(clinic_id)))


async def run_first_load(clinic_id: UUID) -> dict:
    async with worker_session() as db:
        return {"status": await first_load.run(db, clinic_id)}


def alert_emails_job():
    """The job line_queue.EMAIL_JOB names: send the alert emails that are due."""
    return asyncio.run(_run_job(send_alert_emails()))


async def send_alert_emails() -> dict:
    async with worker_session() as db:
        result = await alert_emails.send_due(db)
    if result["more_due"]:
        await line_queue.ring_alert_emails()  # behind whatever else is waiting
    return result


def account_emails_job():
    """The job line_queue.ACCOUNT_EMAIL_JOB names: send the account and team emails that are due."""
    return asyncio.run(_run_job(send_account_emails()))


async def send_account_emails() -> dict:
    async with worker_session() as db:
        result = await account_emails.send_due(db)
    if result["more_due"]:
        await line_queue.ring_account_emails()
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
        await disconnect_app_redis()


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
