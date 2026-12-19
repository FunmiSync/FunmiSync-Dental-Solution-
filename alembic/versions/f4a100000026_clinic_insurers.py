"""Each clinic's insurers, matched once to the clearinghouse's.

Revision ID: f4a100000026
Revises: f4a100000025

Insurance eligibility, step 2 (owner, 2026-12-17). A check names its insurer by the
clearinghouse's id, which a clinic's dental system does not hold: it has the name the clinic's
team typed, and the electronic id its claims go by when one was entered.

- clinic_insurers: one row per clinic and carrier of its dental system: which of the
  clearinghouse's insurers it is (by its electronic id, else by its exact name), or the nearest
  few for a person to choose from when FumiSync cannot tell. Looked up once, so the next patient
  with the same insurer costs no search, and the clinic is asked about a carrier once, not at
  every visit (app.services.eligibility.insurers, app.domain.insurers). No patient is named in it.

Additive for the previous code: it never reads the new table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000026"
down_revision = "f4a100000025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "clinic_insurers",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("carrier_ref", sa.String(40), nullable=False),
        sa.Column("carrier_name", sa.String(200), nullable=False),
        sa.Column("carrier_payer_id", sa.String(40), nullable=False, server_default=""),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("matched_by", sa.String(8), nullable=True),
        sa.Column("payer_ref", sa.String(40), nullable=True),
        sa.Column("payer_id", sa.String(40), nullable=True),
        sa.Column("payer_name", sa.String(200), nullable=True),
        sa.Column("payer_checks", sa.String(16), nullable=True),
        sa.Column("offered", postgresql.JSON(), nullable=True),
        sa.Column("looked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("chosen_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.UniqueConstraint("clinic_id", "carrier_ref", name="uq_clinic_insurer_carrier"),
        sa.CheckConstraint("state IN ('matched', 'to_choose', 'not_found')", name="ck_clinic_insurer_state"),
        sa.CheckConstraint("state <> 'matched' OR (payer_ref IS NOT NULL AND payer_id IS NOT NULL)",
                           name="ck_clinic_insurer_matched"),
    )
    op.create_index("ix_clinic_insurers_id", "clinic_insurers", ["id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_clinic_insurers_id", table_name="clinic_insurers")
    op.drop_table("clinic_insurers")
