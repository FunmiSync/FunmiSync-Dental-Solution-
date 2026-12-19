"""Eligibility settings: the rest of a clinic's switches, and its admin's permission.

Revision ID: f4a100000028
Revises: f4a100000027

Insurance eligibility, step 4 (owner's approved settings design, 2026-12-15): a clinic's admin
switches eligibility on with the clinic's NPI and their permission, and the team chooses how
checks run and who hears when one needs fixing.

- clinic_eligibility gains what the settings page changes: write_back (the day of a check is also
  written to the patient's plan in the dental system, on by default), bell (a notice in the app
  for a visit that needs fixing, on by default), morning_email (off by default), and emailed_on
  (the clinic's own day the morning email was last decided for).
- eligibility_permissions keeps the proof that a clinic's admin allowed checks under an NPI: the
  number and what the national registry showed for it, the version of the eligibility terms, who
  agreed (their name, email and role as they were), the address and browser it came from, and
  when. Ids are kept without foreign keys, as in agreement_acceptances, so the proof outlives a
  removed person or clinic. Rows are final: a trigger refuses any change or deletion. One row per
  clinic, NPI and terms version: switching off and on again asks nothing new.
- user_notifications gains subject_key: what in the clinic a notice is about, so the notice for a
  visit that needs fixing can be taken out of the bell by itself once the visit is fixed. Empty
  for every notice there is today.

Additive for the previous code: it never reads the new columns or the new table, and each new
column has a default.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000028"
down_revision = "f4a100000027"
branch_labels = None
depends_on = None

FINAL_FUNCTION = """
CREATE OR REPLACE FUNCTION eligibility_permissions_are_final() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'eligibility_permissions rows are final: they cannot be changed or deleted';
END;
$$ LANGUAGE plpgsql
"""
FINAL_TRIGGER = """
CREATE TRIGGER eligibility_permissions_are_final BEFORE UPDATE OR DELETE ON eligibility_permissions
FOR EACH ROW EXECUTE FUNCTION eligibility_permissions_are_final()
"""


def upgrade() -> None:
    op.add_column("clinic_eligibility", sa.Column("write_back", sa.Boolean(), nullable=False, server_default="true"))
    op.add_column("clinic_eligibility", sa.Column("bell", sa.Boolean(), nullable=False, server_default="true"))
    op.add_column("clinic_eligibility",
                  sa.Column("morning_email", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("clinic_eligibility", sa.Column("emailed_on", sa.Date(), nullable=True))

    op.create_table(
        "eligibility_permissions",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("clinic_name", sa.String(), nullable=False),
        sa.Column("npi", sa.String(10), nullable=False),
        sa.Column("npi_name", sa.String(), nullable=False),
        sa.Column("npi_kind", sa.String(12), nullable=False),
        sa.Column("npi_speciality", sa.String(), nullable=True),
        sa.Column("npi_address", sa.String(), nullable=True),
        sa.Column("terms_version", sa.String(20), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("signer_name", sa.String(), nullable=False),
        sa.Column("signer_email", sa.String(), nullable=False),
        sa.Column("signer_role", sa.String(20), nullable=True),
        sa.Column("ip_address", sa.String(), nullable=True),
        sa.Column("user_agent", sa.String(), nullable=True),
        sa.Column("given_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.CheckConstraint("npi_kind IN ('organisation', 'individual')", name="ck_eligibility_permission_kind"),
        sa.UniqueConstraint("clinic_id", "npi", "terms_version", name="uq_eligibility_permission"),
    )
    op.create_index("ix_eligibility_permissions_id", "eligibility_permissions", ["id"], unique=True)
    op.execute(FINAL_FUNCTION)
    op.execute(FINAL_TRIGGER)

    op.add_column("user_notifications", sa.Column("subject_key", sa.String(64), nullable=True))
    op.create_index("ix_user_notifications_subject", "user_notifications", ["clinic_id", "kind", "subject_key"],
                    postgresql_where=sa.text("subject_key IS NOT NULL"))


def downgrade() -> None:
    # The permissions are lost with their table, and every clinic's choices with their columns;
    # the previous code reads neither.
    op.drop_index("ix_user_notifications_subject", table_name="user_notifications")
    op.drop_column("user_notifications", "subject_key")
    op.execute("DROP TRIGGER IF EXISTS eligibility_permissions_are_final ON eligibility_permissions")
    op.execute("DROP FUNCTION IF EXISTS eligibility_permissions_are_final()")
    op.drop_index("ix_eligibility_permissions_id", table_name="eligibility_permissions")
    op.drop_table("eligibility_permissions")
    op.drop_column("clinic_eligibility", "emailed_on")
    op.drop_column("clinic_eligibility", "morning_email")
    op.drop_column("clinic_eligibility", "bell")
    op.drop_column("clinic_eligibility", "write_back")
