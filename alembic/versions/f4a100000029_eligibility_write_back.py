"""Eligibility write-back: the day a patient's coverage was verified, owed to the dental system.

Revision ID: f4a100000029
Revises: f4a100000028

Insurance eligibility, step 6 (owner's approved settings design, 2026-12-15: "Write the result to
the dental system"): when an insurer confirms a patient's coverage, FumiSync writes that day to
the patient's plan in the clinic's dental system, where its own team reads it.

eligibility_checks gains what that takes:
- coverage_ref: the dental system's id for the patient on the plan that was asked about. An id
  of the system's own row, not the member ID.
- write_back: owed, written or not_written; empty when there is nothing to write (every check
  there is today).
- write_due_at: when an owed day is written next; a worker on it moves this forward.
- write_tries: how many times it was tried.
- written_at: when it was written.
And an index for the worker's question, "which days are owed now".

Additive for the previous code: it never reads the new columns, and each is empty or has a default.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000029"
down_revision = "f4a100000028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("eligibility_checks", sa.Column("coverage_ref", sa.BigInteger(), nullable=True))
    op.add_column("eligibility_checks", sa.Column("write_back", sa.String(12), nullable=True))
    op.add_column("eligibility_checks", sa.Column("write_due_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("eligibility_checks", sa.Column("write_tries", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("eligibility_checks", sa.Column("written_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint("ck_eligibility_check_write_back", "eligibility_checks",
                               "write_back IS NULL OR write_back IN ('owed', 'written', 'not_written')")
    op.create_check_constraint("ck_eligibility_check_write_owed", "eligibility_checks",
                               "write_back IS NULL OR write_back <> 'owed' OR "
                               "(write_due_at IS NOT NULL AND coverage_ref IS NOT NULL)")
    op.create_index("ix_eligibility_checks_write_due", "eligibility_checks", ["write_due_at"],
                    postgresql_where=sa.text("write_back = 'owed'"))


def downgrade() -> None:
    # Days still owed are lost with their columns: the previous code writes none.
    op.drop_index("ix_eligibility_checks_write_due", table_name="eligibility_checks")
    op.drop_constraint("ck_eligibility_check_write_owed", "eligibility_checks", type_="check")
    op.drop_constraint("ck_eligibility_check_write_back", "eligibility_checks", type_="check")
    op.drop_column("eligibility_checks", "written_at")
    op.drop_column("eligibility_checks", "write_tries")
    op.drop_column("eligibility_checks", "write_due_at")
    op.drop_column("eligibility_checks", "write_back")
    op.drop_column("eligibility_checks", "coverage_ref")
