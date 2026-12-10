"""One request at a time for a named piece of work: a PostgreSQL advisory lock held by the
session's own transaction.

hold_until_commit(db, name) waits until no other transaction holds `name`, then holds it
until this transaction commits or rolls back. Use it around a check-then-insert ("revoke the
pending invite, then issue a new one") so a second request runs after the first has saved,
and sees what it saved. Transaction-level locks work through Supabase's poolers.

The clinic lock (clinic_lock.py) is different: it holds its lock on a connection of its own
for a whole job, and refuses rather than waits.

Other databases (the SQLite tests) have no advisory locks; there this does nothing, and the
unique index behind each rule still refuses a duplicate.
"""
import hashlib

from sqlalchemy import text


def lock_key(name: str) -> int:
    """A signed 64-bit key for the name, as PostgreSQL's advisory locks take."""
    return int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)


async def hold_until_commit(db, name: str) -> None:
    if db.bind.dialect.name != "postgresql":
        return
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key(name)})
