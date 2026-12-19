"""The job that asks the insurers: the eligibility checks that are due (services.eligibility.checks).

The recovery sweep plans FumiSync's own checks and rings this job while any check is due; a
person's "Check" rings it at once. It runs on the clinics' worker, one check at a time, and stops
taking new ones once it has worked BUDGET: the clinic lines wait behind whatever job the worker is
on, and one insurer can take two minutes to answer. What it did not reach is rung again, behind
the other jobs, so checks and bookings take turns.

After the checks, it writes the days that covered answers owe the clinics' dental systems
(services.eligibility.write_back), in a short turn of their own (WRITE_BUDGET): a long morning of
checks never holds them back, and a dental system that is slow never holds the checks.
"""
import asyncio
import time

from app.infrastructure import line_queue
from app.infrastructure.database import worker_session
from app.infrastructure.workers.appointments import _run_job
from app.services.eligibility import checks, write_back

# Seconds a job starts new checks for. Each check is bounded by its own timeouts (the dental
# system's reads, then the insurer's answer), so a job ends within line_queue.ELIGIBILITY_TIMEOUT.
BUDGET = 60
# Seconds it then starts new writes to the dental systems for; each is one short request.
WRITE_BUDGET = 20


def eligibility_checks_job():
    """The job line_queue.ELIGIBILITY_JOB names."""
    return asyncio.run(_run_job(run_checks()))


async def run_checks(*, budget: float = BUDGET) -> dict:
    until = time.monotonic() + budget
    async with worker_session() as db:
        result = await checks.run_due(db, until=until)
        writes = await write_back.write_due(db, until=time.monotonic() + WRITE_BUDGET)
    more_due = any([result.pop("more_due"), writes.pop("more_due")])
    if more_due:
        await line_queue.ring_eligibility_checks()  # behind whatever else is waiting
    return {"status": "checked", **result, "writes": writes, "more_due": more_due}
