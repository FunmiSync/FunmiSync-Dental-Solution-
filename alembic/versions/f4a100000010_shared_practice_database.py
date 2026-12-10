"""A DSO whose clinics share one dental-system database: its changes are sent once for all of them.

Revision ID: f4a100000010
Revises: f4a100000009

Dsos.shares_practice_database: the DSO's answer to "do your clinics share one OpenDental
database?" (owner, 2026-12-08). Every existing DSO answers no: each clinic keeps sending its own
changes, exactly as before.

dso_practice_feeds: the shared sending of a DSO that answered yes: the computer that sends it
(typed once, by the DSO), the clinic whose keys set it up, and its state. Each clinic keeps its
own keys and its own CRM; each change goes to the clinic its clinic number names.

Additive only: the previous code runs on the new schema.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000010"
down_revision = "f4a100000009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("Dsos", sa.Column("shares_practice_database", sa.Boolean(), nullable=False,
                                    server_default=sa.text("false")))
    op.create_table("dso_practice_feeds",
        sa.Column("dso_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("Dsos.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("computer_name", sa.String(), nullable=True),
        sa.Column("sender_clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="SET NULL"), nullable=True),
        sa.Column("changes_connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("changes_problem", sa.String(), nullable=True),
        sa.Column("changes_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_change_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("changes_owed_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.UniqueConstraint("dso_id", name="uq_dso_practice_feed"),
    )
    op.create_index("ix_dso_practice_feeds_id", "dso_practice_feeds", ["id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_dso_practice_feeds_id", table_name="dso_practice_feeds")
    op.drop_table("dso_practice_feeds")
    op.drop_column("Dsos", "shares_practice_database")
