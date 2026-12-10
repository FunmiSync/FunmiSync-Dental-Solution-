"""Start the workers:  python -m app.infrastructure.workers

Two processes, started and watched by this one (owner, 2026-12-10):
- "emails": account and team emails (sign-up codes, password resets, invites), then clinic alert
  emails. Someone waiting at a screen for a code never waits behind a clinic's work, however long
  that takes (a first load, a dental system slow to answer, a long line of changes).
- "clinics": everything else: clinic lines, first loads, a dental system's changes switched off
  and on again, stuck actions, and the recovery sweep.

Each is RQ's worker with its scheduler (delayed jobs: retries, a paused line trying the dental
system again) and the recovery sweep built in (LineWorker); within a process, its queues take
turns. One process alone, for a host that runs them as separate services:
    python -m app.infrastructure.workers emails      (or clinics)

A stop signal (a deploy, Ctrl+C) is passed to both, once: each finishes the job it is on, as RQ
does, and a second signal stops them at once. If one stops on its own, this stops the other and
exits with an error, so the host restarts both: never half a worker that looks alive.
"""
import logging
import signal
import subprocess
import sys
import time

logger = logging.getLogger(__name__)

MODULE = "app.infrastructure.workers"
# Each process's queues: the first is served first when it starts, or when all were idle; then
# they take turns (LineWorker). Every queue in app.infrastructure.queue is in exactly one.
ROLES = {
    "emails": ["account_emails", "alert_emails"],
    "clinics": ["appointments"],
}
# How long the process still running may finish its job after the other stopped on its own,
# before it is ended. Its work is safe in Postgres either way; the sweep picks it up again.
STOP_GRACE = 60
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def run(role: str) -> None:
    """One worker, serving the role's queues until it is stopped."""
    # Imported here: the watching process never connects to Redis or loads the app's jobs.
    from redis import Redis

    from app.config import settings
    from app.infrastructure.workers.line_worker import LineWorker

    # Its own connection: the app's Redis clients time out after 2 seconds, while a worker waits
    # minutes for its next job (RQ raises the timeout of a connection it is given anyway).
    connection = Redis.from_url(settings.redis_url)
    LineWorker(ROLES[role], connection=connection).work(with_scheduler=True)


def supervise(roles=tuple(ROLES), *, poll: float = 1.0) -> int:
    """Start one process per role and watch them. Returns the exit code: 0 once stopped by a
    signal, 1 when one stopped on its own."""
    children: dict[str, subprocess.Popen] = {}
    signals: list[int] = []  # every stop signal received, in order
    passed_on: dict[str, int] = {}  # how many of them each process has been sent

    def note(signum, _frame):
        # Only noted here; the loop below passes it on. A signal can arrive while a process is
        # being started, before it is in `children`, and logging in a handler can deadlock.
        signals.append(signum)

    # Before any starts: a signal while they start is still passed to each one started.
    for signum in STOP_SIGNALS:
        signal.signal(signum, note)
    for role in roles:
        if signals:
            break
        # Each in a session of its own: a signal sent to this process's group (Ctrl+C in a
        # terminal) reaches only this one, which passes it on once. Twice would stop them mid-job.
        children[role] = subprocess.Popen([sys.executable, "-m", MODULE, role], start_new_session=True)
        passed_on[role] = 0
    logger.info("Workers started: %s", ", ".join(f"{role} (pid {child.pid})" for role, child in children.items()))

    while True:
        for role, child in children.items():
            while passed_on[role] < len(signals):
                signum = signals[passed_on[role]]
                passed_on[role] += 1
                if child.poll() is None:
                    logger.info("Stopping the %s worker (signal %s); it finishes its job first", role, signum)
                    child.send_signal(signum)
        ended = {role: child.returncode for role, child in children.items() if child.poll() is not None}
        if signals and len(ended) == len(children):
            logger.info("Workers stopped")
            return 0
        if ended and not signals:
            for role, code in ended.items():
                logger.error("The %s worker stopped on its own (exit code %s); stopping the other so both restart",
                             role, code)
            _end([child for role, child in children.items() if role not in ended])
            return 1
        time.sleep(poll)


def _end(children) -> None:
    """Ask each to stop after its job; end any still running after STOP_GRACE."""
    for child in children:
        child.terminate()
    deadline = time.monotonic() + STOP_GRACE
    for child in children:
        try:
            child.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
        return supervise()
    if len(args) != 1 or args[0] not in ROLES:
        print(f"usage: python -m {MODULE} [{' | '.join(ROLES)}]", file=sys.stderr)
        return 2
    run(args[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
