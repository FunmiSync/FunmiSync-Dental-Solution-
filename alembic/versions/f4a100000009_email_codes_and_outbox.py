"""Sign-up codes, password resets and account emails; users.username becomes users.full_name.

Revision ID: f4a100000009
Revises: f4a100000008

pending_signups: a sign-up waiting for its emailed code. No user exists until the code is
entered (owner, 2026-12-08: no code, no account).

email_codes: the 6-digit code last emailed to an address for one purpose (signing up, a password
reset), kept only as a keyed hash, with how many went out this hour.

outbound_emails: an outbox of emails to one person (codes, invites, a new clinic), saved with what
they are about and sent by the worker, never by the API.

users.username is renamed full_name: it always held the person's name, and emails now greet
people by it. Every existing account counts as verified: nothing about them changes.

The previous code reads users.username: deploy the new code with this migration, not before.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000009"
down_revision = "f4a100000008"
branch_labels = None
depends_on = None


def _id():
    return sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def upgrade() -> None:
    op.alter_column("users", "username", new_column_name="full_name")

    op.create_table("pending_signups",
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("full_name", sa.String(), nullable=False),
        sa.Column("password", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        _id(),
        sa.UniqueConstraint("email"),
    )
    op.create_index("ix_pending_signups_id", "pending_signups", ["id"], unique=True)

    op.create_table("email_codes",
        sa.Column("purpose", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("code_hash", sa.String(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("wrong_tries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sends", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        _id(),
        sa.UniqueConstraint("purpose", "email", name="uq_email_code_purpose_email"),
    )
    op.create_index("ix_email_codes_id", "email_codes", ["id"], unique=True)

    op.create_table("outbound_emails",
        sa.Column("to_email", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("data", sa.Text(), nullable=True),
        sa.Column("replace_key", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(), nullable=True),
        _id(),
    )
    op.create_index("ix_outbound_emails_id", "outbound_emails", ["id"], unique=True)
    op.create_index("ix_outbound_emails_due", "outbound_emails", ["next_attempt_at"],
                    postgresql_where=sa.text("next_attempt_at IS NOT NULL"))
    op.create_index("ix_outbound_emails_waiting", "outbound_emails", ["to_email", "replace_key"],
                    postgresql_where=sa.text("next_attempt_at IS NOT NULL"))


def downgrade() -> None:
    # Codes, sign-ups still waiting and emails not yet sent are lost; the previous code knows none of them.
    op.drop_index("ix_outbound_emails_waiting", table_name="outbound_emails")
    op.drop_index("ix_outbound_emails_due", table_name="outbound_emails")
    op.drop_index("ix_outbound_emails_id", table_name="outbound_emails")
    op.drop_table("outbound_emails")
    op.drop_index("ix_email_codes_id", table_name="email_codes")
    op.drop_table("email_codes")
    op.drop_index("ix_pending_signups_id", table_name="pending_signups")
    op.drop_table("pending_signups")
    op.alter_column("users", "full_name", new_column_name="username")
