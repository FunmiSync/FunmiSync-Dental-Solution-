"""FumiSync's fee on a wallet top-up.

Revision ID: f4a100000015
Revises: f4a100000014

payment_transactions.fee_minor (owner, 2026-12-09): what the customer paid FumiSync on top of the
top-up, through ToroForge's commissionrate (services.billing.funding_fees): 0.3% by card, $1 by
bank transfer. Existing rows had no fee, so they read 0.

Additive only: the previous code runs on the new schema, and leaves it 0.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000015"
down_revision = "f4a100000014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_transactions",
                  sa.Column("fee_minor", sa.BigInteger(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("payment_transactions", "fee_minor")
