"""What the dashboard needs to know about each visit.

Revision ID: f4a100000020
Revises: f4a100000019

Owner, 2026-12-15: the Overview shows how bookings turn into visits, from both systems (who
booked them, how far ahead, how often they moved, first visits). appointments gains:
- booked_by: "crm" (booked in the CRM: marketing) or "practice" (in the dental system: the front
  desk); NULL when not known.
- booked_at: when it was booked. NULL: not known.
- times_moved: how many times its time changed after it was booked (0 for rows already saved:
  their moves were not counted).
- new_patient: the patient's first visit, as the dental system marks it; NULL: not said.
Two indexes: a clinic's visits by day, and its bookings by when they were made.

Rows already saved are filled in from their sync history: the direction of their first sync
says where they were booked (CRM to dental system: "crm"; the other way: "practice"), and they
were booked when FumiSync first saved them. A row the clinic's first load made is left NULL: it
was booked before FumiSync, and the first sync says only which system FumiSync copied it from.

Additive only: the previous code runs on the new schema and leaves the new columns as they are.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000020"
down_revision = "f4a100000019"
branch_labels = None
depends_on = None

# The enum keeps SyncDirection's names (CRM_TO_OD); compared without case, so its values match too.
BACKFILL = """
WITH first_sync AS (
    SELECT DISTINCT ON (logs.appointment_id) logs.appointment_id, lower(logs.direction::text) AS direction
    FROM appointment_sync_logs AS logs
    WHERE logs.appointment_id IS NOT NULL
    ORDER BY logs.appointment_id, logs.started_at
), first_loaded AS (
    SELECT DISTINCT logs.appointment_id
    FROM appointment_sync_logs AS logs
    JOIN inbound_events AS events ON events.id = logs.inbound_event_id
    WHERE events.first_load AND logs.appointment_id IS NOT NULL
)
UPDATE appointments
SET booked_by = CASE first_sync.direction WHEN 'crm_to_od' THEN 'crm' ELSE 'practice' END,
    booked_at = appointments.created_at
FROM first_sync
WHERE first_sync.appointment_id = appointments.id
  AND appointments.booked_by IS NULL
  AND first_sync.direction IN ('crm_to_od', 'od_to_crm')
  AND appointments.id NOT IN (SELECT appointment_id FROM first_loaded)
"""


def upgrade() -> None:
    op.add_column("appointments", sa.Column("booked_by", sa.String(), nullable=True))
    op.add_column("appointments", sa.Column("booked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("appointments", sa.Column("times_moved", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("appointments", sa.Column("new_patient", sa.Boolean(), nullable=True))
    op.create_index("ix_appointments_clinic_date", "appointments", ["clinic_id", "date"])
    op.create_index("ix_appointments_clinic_booked_at", "appointments", ["clinic_id", "booked_at"])
    op.execute(BACKFILL)


def downgrade() -> None:
    op.drop_index("ix_appointments_clinic_booked_at", table_name="appointments")
    op.drop_index("ix_appointments_clinic_date", table_name="appointments")
    for column in ("new_patient", "times_moved", "booked_at", "booked_by"):
        op.drop_column("appointments", column)
