"""What a clinic's old dental-system keys set up, still to be stopped with them.

Revision ID: f4a100000011
Revises: f4a100000010

practice_sending_cleanups (Codex review, 2026-12-09): a sending belongs to the key that made it
(OpenDental: a subscription, to its customer key), and only that key can stop it. When a clinic
saves new keys, the old ones are kept here, encrypted, in the same commit, and the row is removed
once the stop is done: a dental system down at that moment still has it stopped later, by the
worker's sweep (services.practice_cleanups).

Additive only: the previous code runs on the new schema.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000011"
down_revision = "f4a100000010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("practice_sending_cleanups",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("keys", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
    )
    op.create_index("ix_practice_sending_cleanups_id", "practice_sending_cleanups", ["id"], unique=True)
    op.create_index("ix_practice_sending_cleanups_clinic_id", "practice_sending_cleanups", ["clinic_id"])


def downgrade() -> None:
    op.drop_index("ix_practice_sending_cleanups_clinic_id", table_name="practice_sending_cleanups")
    op.drop_index("ix_practice_sending_cleanups_id", table_name="practice_sending_cleanups")
    op.drop_table("practice_sending_cleanups")
