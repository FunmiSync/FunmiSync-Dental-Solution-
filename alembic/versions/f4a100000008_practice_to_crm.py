"""Dental-system changes go to the CRM too (OpenDental -> GoHighLevel).

Revision ID: f4a100000008
Revises: f4a100000007

inbound_events.origin says where a change came from: "crm" (every event saved so far) or
"practice" (the dental system's webhook). Both join the clinic's one line, so the two
directions are worked through in the order they arrived.

inbound_events.replayed_at: when our team resent the change from the dead queue. A resent change
is bulk work: its calls to the dental system wait for turns no live change wants.

appointments.broken_kind keeps why a Broken appointment broke ("no_show" or "cancelled"), as the
dental system said, so the CRM shows a no-show as one.

clinic_integrations (the practice row) gets what telling the dental system where to send its
changes needs: the computer that sends them (computer_name, typed by the clinic), when the
clinic's first load finished (first_load_done_at: nothing is sent before), what FumiSync last
saw of the sending (changes_connected_at, changes_problem, changes_check_at, last_change_at), and
the moment the system owes its changes from (changes_owed_from), so a sending set up late, after
a failure, still starts where the first load ended.

Every column is new and nullable (origin has a default), and the previous code never reads them:
it can keep running until the new code is deployed.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000008"
down_revision = "f4a100000007"
branch_labels = None
depends_on = None

_PRACTICE_CHANGES = (
    ("computer_name", sa.String()),
    ("first_load_done_at", sa.DateTime(timezone=True)),
    ("changes_connected_at", sa.DateTime(timezone=True)),
    ("changes_problem", sa.String()),
    ("changes_check_at", sa.DateTime(timezone=True)),
    ("last_change_at", sa.DateTime(timezone=True)),
    ("changes_owed_from", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    op.add_column("inbound_events", sa.Column("origin", sa.String(), nullable=False, server_default="crm"))
    op.add_column("inbound_events", sa.Column("replayed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("appointments", sa.Column("broken_kind", sa.String(), nullable=True))
    for name, kind in _PRACTICE_CHANGES:
        op.add_column("clinic_integrations", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(_PRACTICE_CHANGES):
        op.drop_column("clinic_integrations", name)
    op.drop_column("appointments", "broken_kind")
    op.drop_column("inbound_events", "replayed_at")
    op.drop_column("inbound_events", "origin")
