"""One clinic workflow at a time across processes, through any PostgreSQL connection pooler.

The lock is a transaction-level advisory lock, taken on a connection of its own whose
transaction stays open for the whole workflow. The workflow's session commits many times
on its own connection; none of that touches this one. Ending the transaction (or losing
the connection) releases the lock, so it can never be left behind.

Why not a session-level lock (pg_advisory_lock): through a transaction pooler such as
Supabase's on port 6543, a client keeps one PostgreSQL session only until its transaction
ends. A session lock taken in one transaction stays on a server session the pooler then
lends to other clients, who would "hold" it too, and the unlock may run on a session
that never held it. An open transaction keeps its server session, so this lock works the
same through the pooler and on a direct connection.
"""
from contextlib import asynccontextmanager
import hashlib
from sqlalchemy import text

# The lock's transaction sits idle while the workflow runs. A server that ends idle
# transactions sooner would drop the lock mid-turn, so this one is allowed longer than a
# job may run (line_queue.JOB_TIMEOUT, 15 minutes). It also bounds how long a lock can
# outlive a worker that vanished without closing its connection.
HOLD_AT_MOST = "20min"


class ClinicBusyError(ConnectionError):
    pass


def lock_key(clinic_id) -> int:
    return int.from_bytes(hashlib.sha256(f"clinic-sync:{clinic_id}".encode()).digest()[:8], "big", signed=True)


@asynccontextmanager
async def clinic_sync_lock(db, clinic_id):
    bind = db.bind
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Clinic synchronization requires PostgreSQL advisory locks")
    connection = await bind.connect()
    try:
        # The first statement opens the transaction; nothing commits it until the end.
        await connection.execute(text(f"SET LOCAL idle_in_transaction_session_timeout = '{HOLD_AT_MOST}'"))
        acquired = bool((await connection.execute(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                                  {"key": lock_key(clinic_id)})).scalar_one())
        if not acquired:
            raise ClinicBusyError("Clinic synchronization is already processing another event")
        yield
    finally:
        try:
            await connection.rollback()  # ends the transaction, and with it the lock
        except BaseException:
            # Never put back into a pool a connection whose transaction may still be open.
            # Closing an invalidated connection ends the transaction on the server.
            await connection.invalidate()
            raise
        finally:
            await connection.close()
