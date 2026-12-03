"""Count the checks made after a clinic's dental-system keys are rejected.

Revision ID: f4a100000003
Revises: f4a100000002

When the keys are rejected the clinic's line pauses and is checked every 10 minutes,
5 times, then waits for new keys. One column with a default; nothing is rewritten.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000003"
down_revision = "f4a100000002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("registered_clinics", sa.Column("practice_key_checks", sa.Integer(), nullable=False,
                                                  server_default="0"))


def downgrade():
    op.drop_column("registered_clinics", "practice_key_checks")
