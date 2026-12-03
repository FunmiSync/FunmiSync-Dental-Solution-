"""The RQ worker for clinic lines, with the recovery sweep built in.

A clinic's events wait in Postgres; a job in Redis only says "look at clinic X". When that
job is lost (Redis was down when the webhook arrived, Redis restarted, a delayed job was
dropped), the events wait until something rings the clinic again. The sweep is that
something: about every line_queue.SWEEP_EVERY, one worker queues a job that rings every
clinic with work due (clinic_line.wake_waiting_clinics).

It lives in the worker because without a worker nothing is sent anyway: wherever the lines
run, their recovery runs too, with no separate cron job to set up. Start it with
    python -m app.infrastructure.workers
"""
from rq import Worker

from app.infrastructure import line_queue


class LineWorker(Worker):
    """RQ's worker, plus the sweep. RQ runs its maintenance when the worker starts and then
    every maintenance_interval, between jobs or while it waits for one; the sweep is queued
    there. With several workers, only the first to check in each interval queues it."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("maintenance_interval", line_queue.SWEEP_EVERY)
        super().__init__(*args, **kwargs)

    def run_maintenance_tasks(self):
        super().run_maintenance_tasks()
        line_queue.queue_sweep()
