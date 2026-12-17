"""Writes a dental system may not have written, and fair turns sending them again.

Revision ID: f4a100000025
Revises: f4a100000024

Review, 2026-12-16 (Dentrix, Eaglesoft, Dentrix Enterprise, through NexHealth):

- practice_writes.older_unanswered: how many older writes of the same appointment a write
  replaced before their word came. NexHealth's word names only the appointment, so while one may
  still come, a failure is in doubt: the write is sent again to be sure, never failed on it (an
  older change's timeout failed the newer one). 0 for every write already saved: nothing is in
  doubt that was not before.
- practice_writes.turn_at: a write's last turn at being sent again (sent, tried, or its clinic
  busy), so every clinic takes its turn (the same 40 clinics, in no order, could take every run,
  and a busy one kept its place). Empty: never had one, first.
- practice_writes.doubt_until: once a write was sent again to be sure, a word dated up to here
  may still be an older write's, delayed: it never fails the write (a delayed older timeout
  failed the change just sent again).
- practice_writes.state may be 'check': a booking sent again whose answer was lost, found later by
  the stuck-operations check, whose word may have come and gone meanwhile: read until it is known
  (one was left Pending for good); and 'review': one whose read could not tell, a day past its
  visit's time, left to the clinic's team to check. Downgraded, both are 'pending' again.
- external_operations.checked_at / next_check_at: when the automatic check last asked a provider
  about a stuck action, and when it asks again (5 minutes for one still waiting, 15 after an error,
  an hour for one that needs a person). Those needing a person were asked first on every run, and
  newer ones behind them never were. Empty: never asked, first.
- payment_transactions.checked_at / next_check_at: the same for what is asked of ToroForge (top-ups
  being paid or watched for a late payment, funding starts whose answer was lost), so the database
  picks the next few in order instead of every candidate being read and sorted. Top-ups asked
  before this kept it in their details: read as never asked, so each is asked once more.

Additive for the previous code: it never reads the new columns, and the default fills the count. It
never writes 'check' or 'review' either; the code that does needs this migration first.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000025"
down_revision = "f4a100000024"
branch_labels = None
depends_on = None

STATES = "state IN ('pending', 'resend', 'check', 'review', 'written', 'failed')"
OLD_STATES = "state IN ('pending', 'resend', 'written', 'failed')"


def upgrade() -> None:
    op.add_column("practice_writes", sa.Column("older_unanswered", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("practice_writes", sa.Column("turn_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("external_operations", sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("external_operations", sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("practice_writes", sa.Column("doubt_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payment_transactions", sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payment_transactions", sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint("ck_practice_write_state", "practice_writes", type_="check")
    op.create_check_constraint("ck_practice_write_state", "practice_writes", STATES)


def downgrade() -> None:
    op.execute("UPDATE practice_writes SET state = 'pending' WHERE state IN ('check', 'review')")
    op.drop_constraint("ck_practice_write_state", "practice_writes", type_="check")
    op.create_check_constraint("ck_practice_write_state", "practice_writes", OLD_STATES)
    op.drop_column("payment_transactions", "next_check_at")
    op.drop_column("payment_transactions", "checked_at")
    op.drop_column("practice_writes", "doubt_until")
    op.drop_column("external_operations", "next_check_at")
    op.drop_column("external_operations", "checked_at")
    op.drop_column("practice_writes", "turn_at")
    op.drop_column("practice_writes", "older_unanswered")
