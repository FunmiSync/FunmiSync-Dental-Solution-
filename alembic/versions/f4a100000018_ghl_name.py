"""GoHighLevel saved as "ghl" everywhere; the CRM events older code saved retired unsent.

Revision ID: f4a100000018
Revises: f4a100000017

The integrations restructure named GoHighLevel "ghl", the name its adapter answers to
(integrations.crm.registry). Clinics registered before it still say "gohighlevel", which no
adapter answers to: their webhooks were refused and the worker failed every CRM change they had
waiting (owner, 2026-12-10). Renamed in the three places it is kept: registered_clinics.crm_type,
a CRM connection's clinic_integrations.provider, and inbound_events.crm_type. Their webhook
address names "ghl" from now on (Settings shows it); a CRM workflow still sending to the old one
needs the new one.

Their events still open in the line are retired first (owner, 2026-12-10): saved by the older
code and never sent, they are months old, and sent now they would put old bookings in the dental
system today. Closed as "retired" (clinic_line.RETIRED): kept for the record, never sent. No event
under the old name can be new: since the restructure, a webhook under it is refused.

The worker may be partway through one of these clinics' lines, about to save an event it is on as
retrying, over "retired". So this first takes each such clinic's lock, as the worker does
(infrastructure.clinic_lock), waiting for the worker's turn there to end, and holds it until it
commits: the worker then finds the clinic busy, and next time, nothing left to send. Retired before
the rename, in one transaction: no worker ever sees one of them under a name that works.

Downgrade changes nothing: the code of f4a100000017 already says "ghl", and reopening the retired
events would send them.
"""
import hashlib

from alembic import op
import sqlalchemy as sa

revision = "f4a100000018"
down_revision = "f4a100000017"
branch_labels = None
depends_on = None

OLD, NEW = "gohighlevel", "ghl"
RETIRED = "retired"
CLOSED = ("processed", "superseded", RETIRED)  # clinic_line.DONE
REASON = ("Retired unsent: saved by an older FumiSync version under GoHighLevel's old name, and too "
          "old to send")
# The worker holds a clinic's lock for one turn (a few minutes at most); waiting longer means
# something else is wrong, so the migration stops, changing nothing, and can be run again.
LOCK_WAIT = "10min"


def lock_key(clinic_id) -> int:
    """infrastructure.clinic_lock.lock_key, copied: a migration never imports the app, whose
    code moves on after it."""
    return int.from_bytes(hashlib.sha256(f"clinic-sync:{clinic_id}".encode()).digest()[:8], "big", signed=True)


def _open_events(where: str) -> sa.TextClause:
    return sa.text(f"{where} WHERE crm_type = :old AND processing_status NOT IN :closed").bindparams(
        sa.bindparam("closed", expanding=True))


def upgrade() -> None:
    connection = op.get_bind()
    still_open = {"old": OLD, "closed": list(CLOSED)}
    renamed = {"old": OLD, "new": NEW}
    clinics = connection.execute(_open_events("SELECT DISTINCT clinic_id FROM inbound_events"),
                                 still_open).scalars().all()
    if clinics:
        connection.execute(sa.text(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'"))
        connection.execute(sa.text(f"SET LOCAL statement_timeout = '{LOCK_WAIT}'"))
        for clinic_id in sorted(clinics, key=str):  # one order, so two runs never wait on each other
            connection.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key(clinic_id)})
    connection.execute(_open_events(
        "UPDATE inbound_events SET processing_status = :retired, next_attempt_at = NULL, "
        "failure_reason = :reason, processed_at = now()"), {**still_open, "retired": RETIRED, "reason": REASON})
    connection.execute(sa.text("UPDATE inbound_events SET crm_type = :new WHERE crm_type = :old"), renamed)
    connection.execute(sa.text("UPDATE registered_clinics SET crm_type = :new WHERE crm_type = :old"), renamed)
    connection.execute(sa.text("UPDATE clinic_integrations SET provider = :new WHERE kind = 'crm' AND provider = :old"),
                       renamed)


def downgrade() -> None:
    """Nothing: see the module docstring."""
