"""One caller at a time for a named piece of work, across processes, refusing rather than
waiting: a PostgreSQL advisory lock held on a connection of its own, as clinic_lock.py holds a
clinic's (see there why a transaction-level lock: it works through Supabase's pooler).

For work that calls another system, and so must stay outside any business transaction: the
lock's connection holds nothing but the lock, while the caller's session commits as it likes.
Ending the lock's transaction, or losing its connection, releases it, so a process that dies
never leaves it behind. A connection lost while the work ran (the server ended it, the network
dropped) has taken the lock with it: the work's own result stands, and a warning is logged
(checked against PostgreSQL and a transaction pooler: tests/test_real_services.py).

Other databases (the SQLite tests) have no advisory locks: there the lock is kept in this
process alone, which is all one process's tests can exercise.
"""
import logging
from contextlib import asynccontextmanager

from sqlalchemy import text

from app.infrastructure.transaction_lock import lock_key

# The lock's transaction sits idle while the work runs; a server ending idle transactions sooner
# would drop it midway. Also how long a lock can outlive a process that vanished without closing.
HOLD_AT_MOST = "10min"

logger = logging.getLogger(__name__)

_held_here: set[str] = set()


@asynccontextmanager
async def alone(db, name: str, *, busy: type[Exception]):
    """Hold name for the block. Raises busy at once when another caller holds it."""
    bind = db.bind
    if bind.dialect.name != "postgresql":
        if name in _held_here:
            raise busy(f"Another caller is doing this right now ({name})")
        _held_here.add(name)
        try:
            yield
        finally:
            _held_here.discard(name)
        return
    connection = await bind.connect()
    try:
        # The first statement opens the transaction; nothing commits it until the end.
        await connection.execute(text(f"SET LOCAL idle_in_transaction_session_timeout = '{HOLD_AT_MOST}'"))
        taken = bool((await connection.execute(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                               {"key": lock_key(name)})).scalar_one())
        if not taken:
            raise busy(f"Another caller is doing this right now ({name})")
        yield
    finally:
        try:
            await connection.rollback()  # ends the transaction, and with it the lock
        except Exception as exc:
            # The connection is gone, and the lock with it: what the work did is not undone by
            # failing here. It is never put back into the pool.
            logger.warning("The work lock's connection was lost before the work ended",
                           extra={"lock": name, "error": type(exc).__name__})
            await connection.invalidate()
        except BaseException:
            # Cancelled while ending it: never put back into a pool a connection whose
            # transaction may still be open.
            await connection.invalidate()
            raise
        finally:
            await connection.close()
