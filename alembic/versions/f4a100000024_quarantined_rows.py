"""Rows a dental system sent that FumiSync could not read, held for our team.

Revision ID: f4a100000024
Revises: f4a100000023

Review, 2026-12-16: a row Open Dental's webhook sent that FumiSync could not read was dropped, and
the delivery answered as taken, so Open Dental never sent it again: the change never reached the
CRM, and nobody knew. NexHealth's unreadable messages and a first load's unreadable rows went the
same way. The owner chose a quarantine (2026-12-16):

- quarantined_rows: each such row, encrypted, saved before the delivery is answered. A copy sent
  again adds to the row it copies (the open fingerprint is unique). Kept at most
  settings.quarantine_keep_days (14 by default), our team told before it goes; removed (payload
  NULL) as soon as it is settled: replayed and gone through, expired, or dropped by our team
  (app.services.quarantine, tools.quarantine).

Additive for the previous code: it never reads the new table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000024"
down_revision = "f4a100000023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quarantined_rows",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=True),
        sa.Column("dso_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("Dsos.id", ondelete="CASCADE"),
                  nullable=True),
        sa.Column("source", sa.String(12), nullable=False),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=True),
        sa.Column("reason", sa.String(300), nullable=False),
        sa.Column("state", sa.String(12), nullable=False, server_default="held"),
        sa.Column("copies", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("event_ids", postgresql.JSON(), nullable=True),
        sa.Column("first_load_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("replayed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.CheckConstraint("state IN ('held', 'replaying', 'recovered', 'expired', 'dropped')",
                           name="ck_quarantined_row_state"),
        sa.CheckConstraint("source IN ('changes', 'message', 'first_load')", name="ck_quarantined_row_source"),
        sa.CheckConstraint("clinic_id IS NOT NULL OR dso_id IS NOT NULL OR source = 'message'",
                           name="ck_quarantined_row_whose"),
        sa.CheckConstraint("state IN ('held', 'replaying') OR payload IS NULL", name="ck_quarantined_row_settled"),
    )
    op.create_index("ix_quarantined_rows_id", "quarantined_rows", ["id"], unique=True)
    op.create_index("uq_quarantined_rows_open_fingerprint", "quarantined_rows", ["fingerprint"], unique=True,
                    postgresql_where=sa.text("state IN ('held', 'replaying')"))
    op.create_index("ix_quarantined_rows_state_expires", "quarantined_rows", ["state", "expires_at"])
    op.create_index("ix_quarantined_rows_clinic", "quarantined_rows", ["clinic_id"])
    op.create_index("ix_quarantined_rows_dso", "quarantined_rows", ["dso_id"])


def downgrade() -> None:
    op.drop_index("ix_quarantined_rows_dso", table_name="quarantined_rows")
    op.drop_index("ix_quarantined_rows_clinic", table_name="quarantined_rows")
    op.drop_index("ix_quarantined_rows_state_expires", table_name="quarantined_rows")
    op.drop_index("uq_quarantined_rows_open_fingerprint", table_name="quarantined_rows")
    op.drop_index("ix_quarantined_rows_id", table_name="quarantined_rows")
    op.drop_table("quarantined_rows")
