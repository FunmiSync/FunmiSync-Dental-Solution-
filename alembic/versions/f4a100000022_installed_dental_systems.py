"""Dentrix, Eaglesoft and Dentrix Enterprise, reached through a program on the clinic's server.

Revision ID: f4a100000022
Revises: f4a100000021

Owner, 2026-12-16: these three are reached through NexHealth's Synchronizer, a program installed on
the clinic's server (app.domain.dental_systems).

- appointments."AptNum", patients.pat_num and appointment_sync_logs.apt_num become BIGINT.
  NexHealth's ids are 64-bit, and its appointment ids are already past 1.8 billion, close to the
  2,147,483,647 an INTEGER holds. OpenDental's numbers fit either way. Postgres rewrites the
  three tables, holding them locked while it does: a few seconds at FumiSync's size.
- clinic_integrations.dentists: the dentist each CRM calendar books with, for a dental system
  that books with one. NULL for the others.
- practice_installs: one row per clinic of these systems: who installs the program, the IT
  contact, the install key FumiSync's team saves, a session asked for and booked, and when the
  program was linked to the clinic; where the clinic is in NexHealth (subdomain, location_id), so
  a webhook message finds it, and when its webhook subscriptions were made.
- practice_writes: each booking or change sent to one of these systems, until the system says it
  is written into the dental system or that it is not (owner, 2026-12-16: Pending, then Synced).
- appointment_sync_logs.write_state: "pending" while such a write waits, then "written".

Additive for the previous code: it never reads the new column or table, and reads the wider
columns as the same Python ints.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000022"
down_revision = "f4a100000021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("appointments", "AptNum", existing_type=sa.Integer(), type_=sa.BigInteger(),
                    existing_nullable=True)
    op.alter_column("patients", "pat_num", existing_type=sa.Integer(), type_=sa.BigInteger(), existing_nullable=True)
    op.alter_column("appointment_sync_logs", "apt_num", existing_type=sa.Integer(), type_=sa.BigInteger(),
                    existing_nullable=True)
    op.add_column("clinic_integrations", sa.Column("dentists", postgresql.JSON(), nullable=True))
    op.create_table(
        "practice_installs",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("installer", sa.String(20), nullable=False),
        sa.Column("it_name", sa.String(), nullable=True),
        sa.Column("it_email", sa.String(), nullable=True),
        sa.Column("it_phone", sa.String(), nullable=True),
        sa.Column("install_key", sa.String(), nullable=True),
        sa.Column("key_saved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("key_emailed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("session_asked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("session_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("subdomain", sa.String(100), nullable=True),
        sa.Column("location_id", sa.BigInteger(), nullable=True),
        sa.Column("subscribed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.CheckConstraint("installer IN ('clinic_it', 'fumisync')", name="ck_practice_install_installer"),
        sa.UniqueConstraint("clinic_id", name="uq_practice_install_clinic"),
        sa.UniqueConstraint("subdomain", "location_id", name="uq_practice_install_location"),
    )
    op.create_index("ix_practice_installs_id", "practice_installs", ["id"], unique=True)
    op.create_table(
        "practice_writes",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sync_log_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("appointment_sync_logs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("appointment_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("apt_num", sa.BigInteger(), nullable=False),
        sa.Column("sent", postgresql.JSON(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("resends", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("replaced", sa.BigInteger(), nullable=True),
        sa.Column("answer", sa.String(60), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.CheckConstraint("kind IN ('create', 'change')", name="ck_practice_write_kind"),
        sa.CheckConstraint("state IN ('pending', 'resend', 'written', 'failed')", name="ck_practice_write_state"),
    )
    op.create_index("ix_practice_writes_id", "practice_writes", ["id"], unique=True)
    op.create_index("ix_practice_writes_clinic_apt", "practice_writes", ["clinic_id", "apt_num"])
    op.create_index("ix_practice_writes_open", "practice_writes", ["state", "sent_at"],
                    postgresql_where=sa.text("state IN ('pending', 'resend')"))
    op.add_column("appointment_sync_logs", sa.Column("write_state", sa.String(10), nullable=True))


def downgrade() -> None:
    op.drop_column("appointment_sync_logs", "write_state")
    op.drop_index("ix_practice_writes_open", table_name="practice_writes")
    op.drop_index("ix_practice_writes_clinic_apt", table_name="practice_writes")
    op.drop_index("ix_practice_writes_id", table_name="practice_writes")
    op.drop_table("practice_writes")
    op.drop_index("ix_practice_installs_id", table_name="practice_installs")
    op.drop_table("practice_installs")
    op.drop_column("clinic_integrations", "dentists")
    # Only while every id still fits an INTEGER: a NexHealth id past it makes this fail, on purpose.
    op.alter_column("appointment_sync_logs", "apt_num", existing_type=sa.BigInteger(), type_=sa.Integer(),
                    existing_nullable=True)
    op.alter_column("patients", "pat_num", existing_type=sa.BigInteger(), type_=sa.Integer(), existing_nullable=True)
    op.alter_column("appointments", "AptNum", existing_type=sa.BigInteger(), type_=sa.Integer(),
                    existing_nullable=True)
