"""The bell carries notices about a clinic, not only its sync alerts.

Revision ID: f4a100000012
Revises: f4a100000011

user_notifications (owner, 2026-12-09): when a DSO switches a clinic off, everyone on the DSO's
team and everyone on the clinic's own team gets a notice in the bell. A notice has no sync alert:
it names its kind, its clinic and its words (message), and dso_id when it was sent to the DSO's
team. Each row is either an alert or a notice with a clinic and words (ck_user_notification_about).

Additive only: every row already saved is a sync alert (kind defaults to it), and the previous
code, which writes alerts only, runs on the new schema. Its list of notifications joins the alert,
so it never shows a notice: deploy the code before the first clinic is switched off.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000012"
down_revision = "f4a100000011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("user_notifications", "alert_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True)
    op.add_column("user_notifications",
                  sa.Column("kind", sa.String(), nullable=False, server_default="sync_alert"))
    op.add_column("user_notifications",
                  sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                            sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=True))
    op.add_column("user_notifications",
                  sa.Column("dso_id", postgresql.UUID(as_uuid=True),
                            sa.ForeignKey("Dsos.id", ondelete="CASCADE"), nullable=True))
    op.add_column("user_notifications", sa.Column("message", sa.Text(), nullable=True))
    op.create_index("ix_user_notifications_clinic_id", "user_notifications", ["clinic_id"])
    op.create_index("ix_user_notifications_dso_id", "user_notifications", ["dso_id"])
    op.create_check_constraint("ck_user_notification_about", "user_notifications",
                               "alert_id IS NOT NULL OR (clinic_id IS NOT NULL AND message IS NOT NULL)")


def downgrade() -> None:
    op.execute("DELETE FROM user_notifications WHERE alert_id IS NULL")
    op.drop_constraint("ck_user_notification_about", "user_notifications", type_="check")
    op.drop_index("ix_user_notifications_dso_id", table_name="user_notifications")
    op.drop_index("ix_user_notifications_clinic_id", table_name="user_notifications")
    op.drop_column("user_notifications", "message")
    op.drop_column("user_notifications", "dso_id")
    op.drop_column("user_notifications", "clinic_id")
    op.drop_column("user_notifications", "kind")
    op.alter_column("user_notifications", "alert_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)
