"""A clinic's start: its keys tested, then its first load.

Revision ID: f4a100000013
Revises: f4a100000012

clinic_first_loads (owner, 2026-12-09): after registration, the first thing FumiSync does is test
the clinic's keys with its dental system and its CRM. When both answer yes, the dental system's
appointments of the coming 60 days are copied to the CRM; when one says a key is not correct,
the clinic is told which, by email and in the bell, and new keys start it again. One row per
clinic, saved with the clinic (services.first_load).

inbound_events.first_load: the line takes those appointments after the clinic's live changes, as
bulk work, with the CRM's automations off.

Additive only: the previous code runs on the new schema. Clinics registered before have no row:
saving their keys again on the settings page starts theirs.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000013"
down_revision = "f4a100000012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("clinic_first_loads",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.String(), nullable=False, server_default="testing_keys"),
        sa.Column("test_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("untested_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("problem", sa.Text(), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("appointments", sa.Integer(), nullable=True),
        sa.Column("queued", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.UniqueConstraint("clinic_id"),
    )
    op.create_index("ix_clinic_first_loads_id", "clinic_first_loads", ["id"], unique=True)
    op.add_column("inbound_events",
                  sa.Column("first_load", sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("inbound_events", "first_load")
    op.drop_index("ix_clinic_first_loads_id", table_name="clinic_first_loads")
    op.drop_table("clinic_first_loads")
