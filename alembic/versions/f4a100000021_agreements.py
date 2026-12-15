"""Who accepted FumiSync's agreements, and which version.

Revision ID: f4a100000021
Revises: f4a100000020

Owner, 2026-12-15: every person accepts the Terms of Service and the Privacy Policy, and each
business signs the Business Associate Agreement (BAA) once, through one of its admins: a DSO for
itself and its clinics, a standalone clinic for itself (app.domain.agreements).

agreement_acceptances keeps the proof: the document and its version, who accepted (their name and
email as they were), the job title and business for a BAA, the address and browser it came from,
and when. Ids are kept without foreign keys, as in audit_logs, so the proof outlives a removed
person. Rows are final: a trigger refuses any change or deletion, as for audit_logs.

Each person accepts a version of their own documents once; each business signs a version of its
BAA once (unique indexes). Nothing exists yet, so everyone is asked the next time they open
FumiSync.

Additive only: the previous code never reads the new table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000021"
down_revision = "f4a100000020"
branch_labels = None
depends_on = None

FINAL_FUNCTION = """
CREATE OR REPLACE FUNCTION agreement_acceptances_are_final() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'agreement_acceptances rows are final: they cannot be changed or deleted';
END;
$$ LANGUAGE plpgsql
"""
FINAL_TRIGGER = """
CREATE TRIGGER agreement_acceptances_are_final BEFORE UPDATE OR DELETE ON agreement_acceptances
FOR EACH ROW EXECUTE FUNCTION agreement_acceptances_are_final()
"""


def upgrade() -> None:
    op.create_table(
        "agreement_acceptances",
        sa.Column("document", sa.String(20), nullable=False),
        sa.Column("version", sa.String(20), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("signer_name", sa.String(), nullable=False),
        sa.Column("signer_email", sa.String(), nullable=False),
        sa.Column("signer_title", sa.String(), nullable=True),
        sa.Column("dso_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("business_name", sa.String(), nullable=True),
        sa.Column("ip_address", sa.String(), nullable=True),
        sa.Column("user_agent", sa.String(), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.CheckConstraint("document IN ('terms', 'privacy', 'baa')", name="ck_agreement_document"),
        sa.CheckConstraint(
            "(document = 'baa' AND signer_title IS NOT NULL AND business_name IS NOT NULL "
            "AND ((dso_id IS NULL) <> (clinic_id IS NULL))) "
            "OR (document <> 'baa' AND dso_id IS NULL AND clinic_id IS NULL)",
            name="ck_agreement_business"),
    )
    op.create_index("ix_agreement_acceptances_id", "agreement_acceptances", ["id"], unique=True)
    op.create_index("uq_agreement_person", "agreement_acceptances", ["user_id", "document", "version"],
                    unique=True, postgresql_where=sa.text("document <> 'baa'"))
    op.create_index("uq_agreement_dso_baa", "agreement_acceptances", ["dso_id", "version"],
                    unique=True, postgresql_where=sa.text("document = 'baa' AND dso_id IS NOT NULL"))
    op.create_index("uq_agreement_clinic_baa", "agreement_acceptances", ["clinic_id", "version"],
                    unique=True, postgresql_where=sa.text("document = 'baa' AND clinic_id IS NOT NULL"))
    op.execute(FINAL_FUNCTION)
    op.execute(FINAL_TRIGGER)


def downgrade() -> None:
    # The proof is lost with the table; the previous code never reads it.
    op.execute("DROP TRIGGER IF EXISTS agreement_acceptances_are_final ON agreement_acceptances")
    op.execute("DROP FUNCTION IF EXISTS agreement_acceptances_are_final()")
    op.drop_index("uq_agreement_clinic_baa", table_name="agreement_acceptances")
    op.drop_index("uq_agreement_dso_baa", table_name="agreement_acceptances")
    op.drop_index("uq_agreement_person", table_name="agreement_acceptances")
    op.drop_index("ix_agreement_acceptances_id", table_name="agreement_acceptances")
    op.drop_table("agreement_acceptances")
