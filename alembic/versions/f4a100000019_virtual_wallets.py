"""Wallets are FumiSync's own: a name, an address and a balance, no ToroForge wallet, no KYC.

Revision ID: f4a100000019
Revises: f4a100000018

Owner, 2026-12-10: FumiSync issues a wallet at once, with an address of its own. The money behind
every balance is in FumiSync's project wallet at ToroForge, which every top-up is paid into
(billing.project_wallet). A transfer from a DSO to its clinic is a move in FumiSync's ledger, to the
clinic's wallet address.

wallets:
- name: from the ToroForge username; a wallet with none gets "Wallet <its id>". Need not be unique.
- address: FumiSync's own, FSW-XXXX-XXXX-XXXX (app.domain.wallet_address), one drawn for each
  wallet. Unique (uq_wallet_address).
- A wallet still pending or failed at ToroForge is made active: nothing is left to fail.
  A new wallet is active from the start (the status default).
- Gone: the ToroForge username, address and encrypted password, kyc_verified,
  last_balance_sync_at and failure_reason, and external_wallet_id (made by the first billing
  migration, efd6c4b95fb6, and never used by the models).

wallet_transfers: gone, what only a transfer through ToroForge had (its TX_ID, failure reason,
the worker's next look, who was told). Refused while a transfer is still pending at ToroForge:
its money may have moved, so our team settles it first (tools.stuck_operations, on the previous
code).

wallet_creation_requests: gone, with its three enum types. A wallet is made in one step now.

external_operations: the journal entries of wallet keys, names, password changes and transfers
are deleted: they hold the wallets' encrypted passwords, and no code reads them any more.
outbound_emails: transfer emails still waiting are dropped (no code renders them any more).

Downgrade puts the columns and the table back, empty: the passwords and ToroForge addresses are
gone. The names go back into external_wallet_username; FumiSync's addresses are dropped.
"""
import secrets

from alembic import op
import sqlalchemy as sa

revision = "f4a100000019"
down_revision = "f4a100000018"
branch_labels = None
depends_on = None

TORO_ACTIONS = ("wallet_keystore", "wallet_tns", "wallet_password_rotation", "wallet_transfer")
CREATION_ENUMS = ("wallet_creation_request_status_enum", "wallet_creation_wallet_type_enum",
                  "wallet_creation_scope_type_enum")
ADDRESS_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_address() -> str:
    """A wallet address as app.domain.wallet_address makes it: eleven random characters, then a
    Luhn mod 32 check character. Copied, because a migration never imports the app, which changes
    after it (tests check the copy's addresses read as the app's)."""
    body = "".join(secrets.choice(ADDRESS_ALPHABET) for _ in range(11))
    total, double = 0, True
    for character in reversed(body):
        addend = ADDRESS_ALPHABET.index(character) * (2 if double else 1)
        total += addend // 32 + addend % 32
        double = not double
    characters = body + ADDRESS_ALPHABET[-total % 32]
    return f"FSW-{characters[0:4]}-{characters[4:8]}-{characters[8:12]}"


def upgrade() -> None:
    bind = op.get_bind()
    pending = bind.execute(sa.text("SELECT count(*) FROM wallet_transfers WHERE status = 'PENDING'")).scalar()
    if pending:
        raise RuntimeError(f"{pending} transfer(s) are still pending at ToroForge: settle them first "
                           "(tools.stuck_operations on the previous code), then run this again")

    op.add_column("wallets", sa.Column("name", sa.String(), nullable=True))
    op.execute("UPDATE wallets SET name = COALESCE(NULLIF(TRIM(external_wallet_username), ''), "
               "'Wallet ' || CAST(id AS VARCHAR))")
    op.alter_column("wallets", "name", nullable=False)

    op.add_column("wallets", sa.Column("address", sa.String(18), nullable=True))
    given = set()
    for (wallet_id,) in bind.execute(sa.text("SELECT id FROM wallets")).fetchall():
        address = new_address()
        while address in given:
            address = new_address()
        given.add(address)
        bind.execute(sa.text("UPDATE wallets SET address = :address WHERE id = :id"),
                     {"address": address, "id": wallet_id})
    op.alter_column("wallets", "address", nullable=False)
    op.create_index("uq_wallet_address", "wallets", ["address"], unique=True)
    op.execute("UPDATE wallets SET status = 'ACTIVE' WHERE status IN ('PENDING', 'FAILED')")
    op.alter_column("wallets", "status", server_default="ACTIVE")
    for column in ("external_wallet_username", "external_wallet_password_encrypted", "external_wallet_address",
                   "last_balance_sync_at", "kyc_verified", "failure_reason", "external_wallet_id"):
        op.drop_column("wallets", column)  # its index goes with it

    op.drop_index("ix_wallet_transfers_next_check_at", table_name="wallet_transfers")
    for column in ("next_check_at", "person_told_at", "external_transaction_id", "failure_reason"):
        op.drop_column("wallet_transfers", column)

    op.drop_table("wallet_creation_requests")  # its indexes go with it
    for enum in CREATION_ENUMS:
        op.execute(f"DROP TYPE IF EXISTS {enum}")

    op.execute(sa.text("DELETE FROM external_operations WHERE action IN :actions")
               .bindparams(sa.bindparam("actions", TORO_ACTIONS, expanding=True)))
    op.execute("DELETE FROM outbound_emails WHERE kind = 'transfer_update' AND sent_at IS NULL")


def downgrade() -> None:
    op.create_table(  # as 920ea50e49c4 made it
        "wallet_creation_requests",
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("scope_type", sa.Enum("DSO", "CLINIC", name="wallet_creation_scope_type_enum"), nullable=False),
        sa.Column("clinic_id", sa.UUID(), nullable=True),
        sa.Column("dso_id", sa.UUID(), nullable=True),
        sa.Column("wallet_id", sa.UUID(), nullable=True),
        sa.Column("wallet_type", sa.Enum("DSO_TREASURY", "CLINIC", name="wallet_creation_wallet_type_enum"),
                  nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("initiated_by_user_id", sa.UUID(), nullable=True),
        sa.Column("status", sa.Enum("IN_PROGRESS", "SUCCEEDED", "FAILED", name="wallet_creation_request_status_enum"),
                  server_default="IN_PROGRESS", nullable=False),
        sa.Column("failure_reason", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.ForeignKeyConstraint(["clinic_id"], ["registered_clinics.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["dso_id"], ["Dsos.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["initiated_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["wallet_id"], ["wallets.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    for name, columns, unique in (
            ("ix_wallet_creation_requests_clinic_id", ["clinic_id"], False),
            ("ix_wallet_creation_requests_clinic_status", ["clinic_id", "status"], False),
            ("ix_wallet_creation_requests_dso_id", ["dso_id"], False),
            ("ix_wallet_creation_requests_dso_status", ["dso_id", "status"], False),
            ("ix_wallet_creation_requests_id", ["id"], True),
            ("ix_wallet_creation_requests_idempotency_key", ["idempotency_key"], True),
            ("ix_wallet_creation_requests_initiated_by_user_id", ["initiated_by_user_id"], False),
            ("ix_wallet_creation_requests_scope_status", ["scope_type", "status"], False),
            ("ix_wallet_creation_requests_scope_type", ["scope_type"], False),
            ("ix_wallet_creation_requests_status", ["status"], False),
            ("ix_wallet_creation_requests_wallet_id", ["wallet_id"], False),
            ("ix_wallet_creation_requests_wallet_type", ["wallet_type"], False)):
        op.create_index(name, "wallet_creation_requests", columns, unique=unique)

    op.add_column("wallet_transfers", sa.Column("failure_reason", sa.String(), nullable=True))
    op.add_column("wallet_transfers", sa.Column("external_transaction_id", sa.String(), nullable=True))
    op.create_index("ix_wallet_transfers_external_transaction_id", "wallet_transfers", ["external_transaction_id"])
    op.add_column("wallet_transfers", sa.Column("person_told_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("wallet_transfers", sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_wallet_transfers_next_check_at", "wallet_transfers", ["next_check_at"])

    op.add_column("wallets", sa.Column("external_wallet_id", sa.String(), nullable=True))
    op.create_index("ix_wallets_external_wallet_id", "wallets", ["external_wallet_id"], unique=True)
    op.add_column("wallets", sa.Column("failure_reason", sa.String(), nullable=True))
    op.add_column("wallets", sa.Column("kyc_verified", sa.Boolean(), server_default="false", nullable=False))
    op.create_index("ix_wallets_kyc_verified", "wallets", ["kyc_verified"])
    op.add_column("wallets", sa.Column("last_balance_sync_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("wallets", sa.Column("external_wallet_address", sa.String(), nullable=True))
    op.create_index("ix_wallets_external_wallet_address", "wallets", ["external_wallet_address"])
    op.add_column("wallets", sa.Column("external_wallet_password_encrypted", sa.String(), nullable=True))
    op.add_column("wallets", sa.Column("external_wallet_username", sa.String(), nullable=True))
    op.create_index("ix_wallets_external_wallet_username", "wallets", ["external_wallet_username"])
    op.execute("UPDATE wallets SET external_wallet_username = name")
    op.alter_column("wallets", "status", server_default="PENDING")
    op.drop_index("uq_wallet_address", table_name="wallets")
    op.drop_column("wallets", "address")
    op.drop_column("wallets", "name")
