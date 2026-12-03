"""The DSO's and the clinics' own audit logs: who did what, as they read it.

Revision ID: f4a100000006
Revises: f4a100000005

Rows of a log (shown = true) say which log they belong to (clinic_id, dso_id, or both), who
did it as they were then (actor_kind, actor_name, actor_email; actor_user_id stays with us),
and what happened in a sentence (summary, target, category). Each log is read newest first,
a page at a time: one partial index per log.

Fresh start: every row already here keeps shown = false and stays for our team only.

Rows are final. A trigger refuses to change or delete any row of audit_logs; the app refuses
too (services.audit_logs). A later migration that must rewrite rows drops the trigger first.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000006"
down_revision = "f4a100000005"
branch_labels = None
depends_on = None

FINAL_FUNCTION = """
CREATE OR REPLACE FUNCTION audit_logs_are_final() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs rows are final: they cannot be changed or deleted';
END;
$$ LANGUAGE plpgsql
"""
FINAL_TRIGGER = """
CREATE TRIGGER audit_logs_are_final BEFORE UPDATE OR DELETE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION audit_logs_are_final()
"""


def upgrade():
    op.add_column("audit_logs", sa.Column("dso_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("audit_logs", sa.Column("shown", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("audit_logs", sa.Column("category", sa.String(), nullable=True))
    op.add_column("audit_logs", sa.Column("summary", sa.Text(), nullable=True))
    op.add_column("audit_logs", sa.Column("target", sa.String(), nullable=True))
    op.add_column("audit_logs", sa.Column("actor_kind", sa.String(), nullable=True))
    op.add_column("audit_logs", sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("audit_logs", sa.Column("actor_name", sa.String(), nullable=True))
    op.add_column("audit_logs", sa.Column("actor_email", sa.String(), nullable=True))
    op.create_index("ix_audit_logs_clinic_log", "audit_logs", ["clinic_id", "created_at", "id"],
                    postgresql_where=sa.text("shown"))
    op.create_index("ix_audit_logs_dso_log", "audit_logs", ["dso_id", "created_at", "id"],
                    postgresql_where=sa.text("shown"))
    op.execute(FINAL_FUNCTION)
    op.execute(FINAL_TRIGGER)


def downgrade():
    # The previous code writes only the old columns and never reads these.
    op.execute("DROP TRIGGER IF EXISTS audit_logs_are_final ON audit_logs")
    op.execute("DROP FUNCTION IF EXISTS audit_logs_are_final()")
    op.drop_index("ix_audit_logs_dso_log", table_name="audit_logs")
    op.drop_index("ix_audit_logs_clinic_log", table_name="audit_logs")
    for column in ("actor_email", "actor_name", "actor_user_id", "actor_kind", "target", "summary", "category",
                   "shown", "dso_id"):
        op.drop_column("audit_logs", column)
