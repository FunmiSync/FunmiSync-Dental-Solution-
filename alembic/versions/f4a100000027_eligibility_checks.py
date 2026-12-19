"""Each clinic's eligibility switch, and one row per check.

Revision ID: f4a100000027
Revises: f4a100000026

Insurance eligibility, step 3 (owner, 2026-12-15 and 2026-12-17): one paid check per visit. A visit
booked more than two days ahead is checked on the last working day before it; one booked nearer is
checked at booking; an answer inside two days counts for the same question asked again.

- clinic_eligibility: one row per clinic that switched eligibility on: its NPI, whether FumiSync
  checks by itself or only when a person asks, and the hour of the morning its checks start. No
  row: off. Nothing writes it yet (the switch-on page is the next step), so no clinic is checked
  until then.
- eligibility_checks: one row per check: which visit (or which person, for a Quick check), when it
  is due, the tries so far, and the result with its reason. No member ID, date of birth or benefit
  is kept: a keyed hash of the question says whether a later one is the same. patient_id: who a
  visit's check is about, so a visit given to another patient never stands by the first one's answer.
  own_turn: which of FumiSync's own checks of a visit, day and patient a row is (0: the first).

Additive for the previous code: it never reads the new tables.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000027"
down_revision = "f4a100000026"
branch_labels = None
depends_on = None

OUTCOMES = ("covered", "not_covered", "to_fix", "unsure", "no_answer", "not_checked", "no_insurance", "self_pay")


def upgrade() -> None:
    op.create_table(
        "clinic_eligibility",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("automatic", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("npi", sa.String(10), nullable=True),
        sa.Column("check_hour", sa.Integer(), nullable=False, server_default="7"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.UniqueConstraint("clinic_id", name="uq_clinic_eligibility_clinic"),
        sa.CheckConstraint("NOT enabled OR npi IS NOT NULL", name="ck_clinic_eligibility_npi"),
        sa.CheckConstraint("check_hour IN (6, 7, 8)", name="ck_clinic_eligibility_hour"),
    )
    op.create_index("ix_clinic_eligibility_id", "clinic_eligibility", ["id"], unique=True)

    op.create_table(
        "eligibility_checks",
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("appointment_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("patient_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("patients.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("patient_ref", sa.BigInteger(), nullable=True),
        sa.Column("person_name", sa.String(200), nullable=True),
        sa.Column("visit_on", sa.Date(), nullable=True),
        sa.Column("asked_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("own_turn", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("asking_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_tried_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(12), nullable=True),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("whose", sa.String(12), nullable=True),
        sa.Column("starts_on", sa.Date(), nullable=True),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.Column("insurer_name", sa.String(200), nullable=True),
        sa.Column("holder", sa.String(12), nullable=True),
        sa.Column("reference", sa.String(64), nullable=True),
        sa.Column("charged", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("fingerprint", sa.String(64), nullable=True),
        sa.Column("counted_from", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("eligibility_checks.id", ondelete="SET NULL"), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.CheckConstraint("kind IN ('visit', 'quick')", name="ck_eligibility_check_kind"),
        sa.CheckConstraint("state IN ('due', 'done', 'dropped')", name="ck_eligibility_check_state"),
        sa.CheckConstraint("outcome IS NULL OR outcome IN (" + ", ".join(f"'{outcome}'" for outcome in OUTCOMES) + ")",
                           name="ck_eligibility_check_outcome"),
        sa.CheckConstraint("state <> 'due' OR due_at IS NOT NULL", name="ck_eligibility_check_due"),
        sa.CheckConstraint("state <> 'done' OR (outcome IS NOT NULL AND checked_at IS NOT NULL)",
                           name="ck_eligibility_check_done"),
    )
    op.create_index("ix_eligibility_checks_id", "eligibility_checks", ["id"], unique=True)
    op.create_index("ix_eligibility_checks_due", "eligibility_checks", ["due_at"],
                    postgresql_where=sa.text("state = 'due'"))
    op.create_index("uq_eligibility_checks_waiting", "eligibility_checks", ["appointment_id"], unique=True,
                    postgresql_where=sa.text("state = 'due'"))
    op.create_index("uq_eligibility_checks_own", "eligibility_checks",
                    ["appointment_id", "visit_on", "patient_id", "own_turn"],
                    unique=True, postgresql_where=sa.text("asked_by IS NULL AND state <> 'dropped'"))
    op.create_index("ix_eligibility_checks_appointment", "eligibility_checks", ["appointment_id", "created_at"])
    op.create_index("ix_eligibility_checks_answer", "eligibility_checks", ["clinic_id", "fingerprint", "checked_at"],
                    postgresql_where=sa.text("fingerprint IS NOT NULL"))


def downgrade() -> None:
    for name in ("ix_eligibility_checks_answer", "ix_eligibility_checks_appointment", "uq_eligibility_checks_own",
                 "uq_eligibility_checks_waiting", "ix_eligibility_checks_due", "ix_eligibility_checks_id"):
        op.drop_index(name, table_name="eligibility_checks")
    op.drop_table("eligibility_checks")
    op.drop_index("ix_clinic_eligibility_id", table_name="clinic_eligibility")
    op.drop_table("clinic_eligibility")
