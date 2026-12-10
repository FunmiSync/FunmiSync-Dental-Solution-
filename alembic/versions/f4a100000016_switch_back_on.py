"""Switching a DSO's clinic back on.

Revision ID: f4a100000016
Revises: f4a100000015

clinic_integrations.changes_resend_from (owner, 2026-12-09): a clinic switched back on within 30
days of being switched off continues from where it stopped. Its dental system sends again every
change since that moment (services.clinic_switch_on, practice_changes.connect). Off longer, it
starts again like a new clinic (its keys tested, then its first load), which needs no column.

Additive only: the previous code runs on the new schema, and leaves it empty.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000016"
down_revision = "f4a100000015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("clinic_integrations",
                  sa.Column("changes_resend_from", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("clinic_integrations", "changes_resend_from")
