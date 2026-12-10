"""Each clinic's connections in their own table: its dental system and its CRM.

Revision ID: f4a100000007
Revises: f4a100000006

clinic_integrations has one row per clinic and kind ("practice", "crm"), so another CRM or
dental system is a new provider, not new columns. credentials keeps the provider's private
values by name, each encrypted on its own: the encrypted values are copied as they are, so
this migration needs no encryption key.

The keys stay in registered_clinics for now, and those columns may be empty from here on
(clinics registered from now on leave them empty): the previous code keeps reading them
until the new code is deployed. A later migration drops them. A clinic the previous code
registers between this migration and the deploy is copied by running the same copy again once
the new code is live (python -m tools.copy_clinic_connections --apply): each copy skips clinics
that already have their connection, so it can run any number of times.

The webhook secret goes to the CRM connection. Whoever set the keys is not known for the
copied rows (keys_changed_by is empty).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a100000007"
down_revision = "f4a100000006"
branch_labels = None
depends_on = None

OLD_COLUMNS = ("od_developer_key", "od_customer_key", "crm_api_key", "location_id", "calendar_id")

COPY_PRACTICE = """
INSERT INTO clinic_integrations (id, clinic_id, kind, provider, credentials, keys_changed_at, created_at)
SELECT gen_random_uuid(), id, 'practice', 'opendental',
       json_build_object('developer_key', od_developer_key, 'customer_key', od_customer_key),
       created_at, now()
FROM registered_clinics
WHERE NOT EXISTS (SELECT 1 FROM clinic_integrations AS copied
                  WHERE copied.clinic_id = registered_clinics.id AND copied.kind = 'practice')
"""
COPY_CRM = """
INSERT INTO clinic_integrations (id, clinic_id, kind, provider, credentials, account_ref, webhook_secret,
                                 keys_changed_at, secret_changed_at, created_at)
SELECT gen_random_uuid(), id, 'crm', lower(crm_type),
       json_build_object('api_key', crm_api_key, 'calendar_id', calendar_id),
       location_id, webhook_secret, created_at, created_at, now()
FROM registered_clinics
WHERE NOT EXISTS (SELECT 1 FROM clinic_integrations AS copied
                  WHERE copied.clinic_id = registered_clinics.id AND copied.kind = 'crm')
"""

# Downgrade: the previous code reads the keys from registered_clinics, so the current ones go
# back there, also for clinics registered since (whose old columns are empty). A clinic with
# no connections and empty old columns stops the downgrade: save its keys first.
COPY_BACK_PRACTICE = """
UPDATE registered_clinics AS clinic
SET od_developer_key = connection.credentials->>'developer_key',
    od_customer_key = connection.credentials->>'customer_key'
FROM clinic_integrations AS connection
WHERE connection.clinic_id = clinic.id AND connection.kind = 'practice'
"""
COPY_BACK_CRM = """
UPDATE registered_clinics AS clinic
SET crm_api_key = connection.credentials->>'api_key',
    calendar_id = COALESCE(connection.credentials->>'calendar_id', clinic.calendar_id),
    location_id = connection.account_ref,
    webhook_secret = connection.webhook_secret
FROM clinic_integrations AS connection
WHERE connection.clinic_id = clinic.id AND connection.kind = 'crm'
"""


def upgrade():
    op.create_table(
        "clinic_integrations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("clinic_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("credentials", postgresql.JSON(), nullable=False),
        sa.Column("account_ref", sa.String(), nullable=True),
        sa.Column("webhook_secret", sa.String(), nullable=True),
        sa.Column("keys_changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("keys_changed_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("secret_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("secret_changed_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("clinic_id", "kind", name="uq_clinic_integration_kind"),
    )
    op.execute(COPY_PRACTICE)
    op.execute(COPY_CRM)
    for column in OLD_COLUMNS:
        op.alter_column("registered_clinics", column, existing_type=sa.String(), nullable=True)


def downgrade():
    op.execute(COPY_BACK_PRACTICE)
    op.execute(COPY_BACK_CRM)
    for column in OLD_COLUMNS:
        op.alter_column("registered_clinics", column, existing_type=sa.String(), nullable=False)
    op.drop_table("clinic_integrations")
