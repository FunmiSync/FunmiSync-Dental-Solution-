"""One clinic per number in a DSO, one stand-alone clinic per name and owner, one pending
invite per person and scope.

Revision ID: f4a100000004
Revises: f4a100000003

Registration and invites check "does it already exist?" and then insert, so two requests at
the same moment (a double click, two admins) could both pass the check. These partial unique
indexes make the database refuse the second insert; the app answers it like any duplicate.

No row is changed. Existing duplicates must be settled by a person, so the upgrade counts
them first and stops, before creating anything, if it finds any.
"""
from alembic import op
import sqlalchemy as sa

revision = "f4a100000004"
down_revision = "f4a100000003"
branch_labels = None
depends_on = None

PENDING = "accepted_at IS NULL AND revoked_at IS NULL"

# name, table, columns, rows it covers
INDEXES = (
    ("uq_dso_clinic_number", "registered_clinics", ["dso_id", "clinic_number"], "dso_id IS NOT NULL"),
    ("uq_standalone_clinic_name", "registered_clinics", ["owner_id", "clinic_name"], "dso_id IS NULL"),
    ("uq_pending_dso_invite", "member_invites", ["email", "dso_id"], f"scope_type = 'DSO' AND {PENDING}"),
    ("uq_pending_clinic_invite", "member_invites", ["email", "clinic_id"], f"scope_type = 'CLINIC' AND {PENDING}"),
)


def _duplicates(table: str, columns: list[str], where: str) -> int:
    grouped = ", ".join(columns)
    return op.get_bind().execute(sa.text(
        f"SELECT count(*) FROM (SELECT 1 FROM {table} WHERE {where} GROUP BY {grouped} HAVING count(*) > 1) AS d"
    )).scalar_one()


def upgrade():
    found = {name: _duplicates(table, columns, where) for name, table, columns, where in INDEXES}
    found = {name: count for name, count in found.items() if count}
    if found:
        raise RuntimeError("Settle these duplicates before upgrading (groups of rows the new rule would refuse): "
                           + ", ".join(f"{name}: {count}" for name, count in found.items()))
    for name, table, columns, where in INDEXES:
        op.create_index(name, table, columns, unique=True, postgresql_where=sa.text(where))


def downgrade():
    for name, table, _, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
