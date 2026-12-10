"""A treasury transfer ToroForge never answered: found out automatically.

Revision ID: f4a100000014
Revises: f4a100000013

wallet_transfers.next_check_at (owner, 2026-12-09): when ToroForge does not answer a transfer, the
worker asks it whether the money moved (the treasury's history, and before "not sent" its balance)
1, 2, 5, 10, 20 and 30 minutes after it was sent, then every 30 minutes, until it knows. The
recovery sweep checks those due, should Redis lose a delayed check.

wallet_transfers.person_told_at: when an answer was unclear and our team and the DSO were told,
so each is told once.

Additive only: the previous code runs on the new schema, and leaves both empty.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000014"
down_revision = "f4a100000013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("wallet_transfers", sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("wallet_transfers", sa.Column("person_told_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_wallet_transfers_next_check_at", "wallet_transfers", ["next_check_at"])


def downgrade() -> None:
    op.drop_index("ix_wallet_transfers_next_check_at", table_name="wallet_transfers")
    op.drop_column("wallet_transfers", "person_told_at")
    op.drop_column("wallet_transfers", "next_check_at")
