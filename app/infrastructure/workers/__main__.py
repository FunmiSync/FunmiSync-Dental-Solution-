"""Start the worker for clinic lines:  python -m app.infrastructure.workers

The same as `rq worker account_emails appointments alert_emails --with-scheduler --worker-class
app.infrastructure.workers.line_worker.LineWorker --url "$REDIS_URL"`, with nothing to forget:
- the scheduler starts delayed jobs (retries, a paused line trying the dental system again);
- LineWorker queues the recovery sweep, which rings clinics whose job was lost, and the
  alert-email job when emails are due;
- account and team emails (sign-up codes, invites), clinic lines and alert emails each have
  their own queue, and the queues take turns (LineWorker): none keeps the others waiting.
"""
from redis import Redis

from app.config import settings
from app.infrastructure.workers.line_worker import LineWorker

# Who goes first when the worker starts, or when all were idle; then they take turns (LineWorker).
QUEUES = ["account_emails", "appointments", "alert_emails"]


def main() -> None:
    # Its own connection: the app's Redis clients time out after 2 seconds, while a worker
    # waits minutes for its next job (RQ raises the timeout of a connection it is given anyway).
    connection = Redis.from_url(settings.redis_url)
    LineWorker(QUEUES, connection=connection).work(with_scheduler=True)


if __name__ == "__main__":
    main()
