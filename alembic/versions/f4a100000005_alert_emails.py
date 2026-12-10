"""One row per person for each clinic alert's email (an outbox).

Revision ID: f4a100000005
Revises: f4a100000004

An alert used to count as emailed once any manager's email went through, so a manager whose
delivery failed was never tried again. Each person's email is now its own row, saved with the
alert and sent by its own job: tried again on its own, and never sent by the clinic's line.

Only adds a table. Alerts raised before it keep their emailed_at and email_error as they are.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000005"
down_revision = "f4a100000004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("alert_emails",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("alert_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("sync_alerts.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(), nullable=True),
        sa.UniqueConstraint("alert_id", "user_id", name="uq_alert_email_recipient"),
    )
    op.create_index("ix_alert_emails_due", "alert_emails", ["next_attempt_at"],
                    postgresql_where=sa.text("next_attempt_at IS NOT NULL"))


def downgrade():
    # The previous code emails from the alert row itself and ignores this table.
    op.drop_index("ix_alert_emails_due", table_name="alert_emails")
    op.drop_table("alert_emails")
