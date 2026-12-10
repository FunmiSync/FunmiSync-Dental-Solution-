"""A receipt for every top-up, and a notice to the rest of the wallet's team.

Revision ID: f4a100000017
Revises: f4a100000016

payment_transactions (owner, 2026-12-10):
- started_by_user_id: who started the top-up. They get the receipt by email when it succeeds
  (services.billing.funding_receipts); nobody else does. Older top-ups have none, and get no
  receipt.
- provider_fee_minor: ToroForge's processing fee, as its payment record reports it (TX_Fee). The
  customer pays it on ToroForge's payment page, so the receipt adds it to show the total paid.
  Empty when ToroForge reported none.

user_notifications: a notice may now be about a DSO's own wallet, which has no clinic. Each row is
an alert, or a notice with words and a clinic or a DSO (ck_user_notification_about).

Additive only: the previous code runs on the new schema, and leaves the new columns empty.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000017"
down_revision = "f4a100000016"
branch_labels = None
depends_on = None

ABOUT_BEFORE = "alert_id IS NOT NULL OR (clinic_id IS NOT NULL AND message IS NOT NULL)"
ABOUT = "alert_id IS NOT NULL OR ((clinic_id IS NOT NULL OR dso_id IS NOT NULL) AND message IS NOT NULL)"


def upgrade() -> None:
    op.add_column("payment_transactions",
                  sa.Column("started_by_user_id", postgresql.UUID(as_uuid=True),
                            sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("payment_transactions", sa.Column("provider_fee_minor", sa.BigInteger(), nullable=True))
    op.drop_constraint("ck_user_notification_about", "user_notifications", type_="check")
    op.create_check_constraint("ck_user_notification_about", "user_notifications", ABOUT)


def downgrade() -> None:
    # The older rule has no room for a notice about a DSO's wallet: those notices go.
    op.execute("DELETE FROM user_notifications WHERE alert_id IS NULL AND clinic_id IS NULL")
    op.drop_constraint("ck_user_notification_about", "user_notifications", type_="check")
    op.create_check_constraint("ck_user_notification_about", "user_notifications", ABOUT_BEFORE)
    op.drop_column("payment_transactions", "provider_fee_minor")
    op.drop_column("payment_transactions", "started_by_user_id")
