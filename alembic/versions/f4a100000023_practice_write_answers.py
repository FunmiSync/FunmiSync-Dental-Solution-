"""What a dental system said of a write before FumiSync had saved it; a first load's unreadable rows.

Revision ID: f4a100000023
Revises: f4a100000022

Review, 2026-12-16: the clinic's server can write a booking (Dentrix, Eaglesoft, Dentrix Enterprise)
before FumiSync has noted it Pending, and NexHealth's word that it is written found nothing to
settle: it was dropped, and the booking read Pending for good.

- practice_write_answers: such a word, kept an hour, until the write it answers is saved and takes
  it (app.services.practice_writes). Only what the word is read by: no patient details.
- practice_writes.answered_at: when the newest word a write took happened, as NexHealth dates it
  (event_time). A word dated before the write was sent is about an earlier write, and one not after
  this is the same word sent again: neither settles it (review, 2026-12-16: a late confirmation of
  an older change, or a repeated failure, settled the newer one).
- clinic_first_loads.unreadable: how many of the appointments a clinic's first load read could not
  be read by FumiSync, so were left out. The settings page said every one was copied.

Additive for the previous code: it never reads the new table or column.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000023"
down_revision = "f4a100000022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "practice_write_answers",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("apt_num", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("result", sa.String(20), nullable=True),
        sa.Column("shown", postgresql.JSON(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("happened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.CheckConstraint("kind IN ('create', 'change')", name="ck_practice_write_answer_kind"),
    )
    op.create_index("ix_practice_write_answers_id", "practice_write_answers", ["id"], unique=True)
    op.create_index("ix_practice_write_answers_clinic_apt", "practice_write_answers", ["clinic_id", "apt_num", "kind"])
    op.create_index("ix_practice_write_answers_received", "practice_write_answers", ["received_at"])
    op.add_column("practice_writes", sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("clinic_first_loads", sa.Column("unreadable", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("clinic_first_loads", "unreadable")
    op.drop_column("practice_writes", "answered_at")
    op.drop_index("ix_practice_write_answers_received", table_name="practice_write_answers")
    op.drop_index("ix_practice_write_answers_clinic_apt", table_name="practice_write_answers")
    op.drop_index("ix_practice_write_answers_id", table_name="practice_write_answers")
    op.drop_table("practice_write_answers")
