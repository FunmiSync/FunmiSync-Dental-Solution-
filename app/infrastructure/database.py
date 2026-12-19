"""Database engines and sessions.

The API and the background worker use the async engine (asyncpg). Alembic
migrations and the offline scripts in tools/ keep a synchronous engine (psycopg2).
"""
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

from app.config import settings

logger = logging.getLogger(__name__)


def _database_url(driver: str, **query: str) -> URL:
    return URL.create(driver, username=settings.database_username, password=settings.database_password,
                      host=settings.database_hostname, port=int(settings.database_portname),
                      database=settings.database_name, query=query)


# Sync URL: Alembic (alembic/env.py) and tools/ connect through psycopg2.
DATABASE_URL = _database_url("postgresql", sslmode="require")
SQLALCHEMY_DATABASE_URL = DATABASE_URL.render_as_string(hide_password=False)

ASYNC_DATABASE_URL = _database_url("postgresql+asyncpg")
# asyncpg takes SSL and the connect timeout as arguments rather than URL parameters.
# Prepared-statement caching is off and statement names are unique, so the app also
# works through Supabase's transaction pooler (port 6543), which cannot keep a
# prepared statement between transactions. The cost is negligible at this scale.
ASYNC_CONNECT_ARGS = {
    "ssl": "require",
    "timeout": 5,
    "statement_cache_size": 0,
    "prepared_statement_cache_size": 0,
    "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
}

engine = create_async_engine(ASYNC_DATABASE_URL, pool_pre_ping=True, pool_recycle=1800, pool_timeout=5,
                             connect_args=ASYNC_CONNECT_ARGS)
class AppSession(AsyncSession):
    """The app's session: in a request, a job or a tool alike.

    Once a commit has saved its work, it drops the caches that work changed (each writer
    notes them with cache.versioned.note_changed, e.g. an audit row notes its logs). A
    rollback forgets them: nothing was saved."""

    async def commit(self) -> None:
        from app.infrastructure.cache.versioned import invalidate_noted
        await super().commit()
        await invalidate_noted(self)

    async def rollback(self) -> None:
        from app.infrastructure.cache.versioned import forget_noted
        forget_noted(self)
        await super().rollback()


# expire_on_commit=False: an async session cannot lazily reload attributes after a
# commit, so committed objects keep their in-memory values; refresh() when needed.
AsyncSessionLocal = async_sessionmaker(engine, class_=AppSession, expire_on_commit=False, autoflush=False)

sync_engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=1800, pool_timeout=5,
                            connect_args={"connect_timeout": 5})
SyncSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=sync_engine)

Base = declarative_base()


async def get_db() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        yield session


@asynccontextmanager
async def worker_session() -> AsyncIterator[AsyncSession]:
    """A session for one background job.

    Each RQ job runs in its own event loop (asyncio.run), and asyncpg connections
    cannot move between loops, so a job gets an unpooled engine it disposes of.
    """
    job_engine = create_async_engine(ASYNC_DATABASE_URL, poolclass=NullPool, connect_args=ASYNC_CONNECT_ARGS)
    try:
        async with async_sessionmaker(job_engine, class_=AppSession, expire_on_commit=False, autoflush=False)() as session:
            yield session
    finally:
        await job_engine.dispose()


async def reload_expired(db: AsyncSession, *entities) -> None:
    """Reload columns a rollback expired, keeping values assigned since then.

    The sync session reloaded an expired attribute silently on first read; an async
    session raises MissingGreenlet instead. Call this before reading a row that a
    rollback (for example a failed provider call in ExternalOperations) may have expired.
    """
    for entity in entities:
        state = inspect(entity)
        if not state.persistent:
            continue
        names = [attribute.key for attribute in state.mapper.column_attrs if attribute.key in state.unloaded]
        # Rows loaded with it expire too: a clinic's connections (integrations), which hold
        # which dental system and CRM it uses and their keys.
        names += [relation.key for relation in state.mapper.relationships
                  if relation.key in state.unloaded and relation.lazy in ("selectin", "joined")]
        if names:
            await db.refresh(entity, attribute_names=names)


# What this code needs beyond f4a100000001 tables: the newest columns and tables it reads
# (migration f4a100000002). Add the next migration's additions here when code starts using them.
REQUIRED_SCHEMA = (
    "SELECT operation_key, request_encrypted FROM external_operations LIMIT 0",
    "SELECT sync_paused_until, practice_key_checks FROM registered_clinics LIMIT 0",  # f4a100000003
    "SELECT last_event_received_at, note_hash FROM appointments LIMIT 0",
    "SELECT sync_log_id, next_attempt_at, alert_id FROM inbound_events LIMIT 0",
    "SELECT id FROM sync_alerts LIMIT 0",
    "SELECT id FROM user_notifications LIMIT 0",
    "SELECT next_attempt_at, attempts, sent_at FROM alert_emails LIMIT 0",  # f4a100000005
    "SELECT dso_id, shown, summary, actor_name, actor_email FROM audit_logs LIMIT 0",  # f4a100000006
    "SELECT clinic_id, kind, credentials, webhook_secret, secret_changed_by "
    "FROM clinic_integrations LIMIT 0",  # f4a100000007
    "SELECT origin, replayed_at FROM inbound_events LIMIT 0",  # f4a100000008
    "SELECT broken_kind FROM appointments LIMIT 0",  # f4a100000008
    "SELECT computer_name, first_load_done_at, changes_connected_at, changes_problem, changes_check_at, "
    "last_change_at, changes_owed_from FROM clinic_integrations LIMIT 0",  # f4a100000008
    "SELECT full_name FROM users LIMIT 0",  # f4a100000009
    "SELECT email, full_name, password, expires_at FROM pending_signups LIMIT 0",  # f4a100000009
    "SELECT purpose, email, code_hash, wrong_tries, sends, window_started_at FROM email_codes LIMIT 0",
    "SELECT to_email, kind, data, replace_key, expires_at, next_attempt_at FROM outbound_emails LIMIT 0",
    'SELECT shares_practice_database FROM "Dsos" LIMIT 0',  # f4a100000010
    "SELECT dso_id, provider, computer_name, sender_clinic_id, changes_connected_at, changes_problem, "
    "changes_check_at, last_change_at, changes_owed_from FROM dso_practice_feeds LIMIT 0",  # f4a100000010
    "SELECT clinic_id, url, keys, attempts, next_try_at, created_at FROM practice_sending_cleanups LIMIT 0",  # f4a100000011
    "SELECT kind, clinic_id, dso_id, message FROM user_notifications LIMIT 0",  # f4a100000012
    "SELECT clinic_id, stage, test_at, untested_since, problem, read_at, appointments, queued "
    "FROM clinic_first_loads LIMIT 0",  # f4a100000013
    "SELECT first_load FROM inbound_events LIMIT 0",  # f4a100000013
    "SELECT name, address FROM wallets LIMIT 0",  # f4a100000019 (f4a100000014's transfer columns are gone)
    "SELECT fee_minor FROM payment_transactions LIMIT 0",  # f4a100000015
    "SELECT changes_resend_from FROM clinic_integrations LIMIT 0",  # f4a100000016
    "SELECT started_by_user_id, provider_fee_minor FROM payment_transactions LIMIT 0",  # f4a100000017
    "SELECT booked_by, booked_at, times_moved, new_patient FROM appointments LIMIT 0",  # f4a100000020
    "SELECT dentists FROM clinic_integrations LIMIT 0",  # f4a100000022
    "SELECT clinic_id, installer, it_name, it_email, it_phone, install_key, key_saved_at, key_emailed_at, "
    "session_asked_at, session_at, linked_at FROM practice_installs LIMIT 0",  # f4a100000022
    "SELECT clinic_id, apt_num, kind, result, shown, received_at, happened_at FROM practice_write_answers LIMIT 0",
    "SELECT id, clinic_id, dso_id, source, provider, fingerprint, payload, reason, state, copies, attempts, event_ids, "
    "first_load_read_at, received_at, last_seen_at, expires_at, escalated_at, replayed_at, settled_at "
    "FROM quarantined_rows LIMIT 0",  # f4a100000024
    "SELECT answered_at FROM practice_writes LIMIT 0",  # f4a100000023
    "SELECT unreadable FROM clinic_first_loads LIMIT 0",  # f4a100000023
    "SELECT older_unanswered, turn_at FROM practice_writes LIMIT 0",  # f4a100000025
    "SELECT checked_at, next_check_at FROM external_operations LIMIT 0",  # f4a100000025
    "SELECT doubt_until FROM practice_writes LIMIT 0",  # f4a100000025
    "SELECT checked_at, next_check_at FROM payment_transactions LIMIT 0",  # f4a100000025
    "SELECT clinic_id, carrier_ref, carrier_name, carrier_payer_id, state, matched_by, payer_ref, payer_id, "
    "payer_name, payer_checks, offered, looked_at, chosen_by FROM clinic_insurers LIMIT 0",  # f4a100000026
    "SELECT clinic_id, enabled, automatic, npi, check_hour FROM clinic_eligibility LIMIT 0",  # f4a100000027
    "SELECT clinic_id, kind, appointment_id, patient_id, patient_ref, person_name, visit_on, asked_by, own_turn, state, "
    "due_at, asking_until, attempts, first_tried_at, outcome, reason, whose, starts_on, ends_on, insurer_name, holder, "
    "reference, charged, fingerprint, counted_from, checked_at, created_at FROM eligibility_checks LIMIT 0",
    "SELECT write_back, bell, morning_email, emailed_on FROM clinic_eligibility LIMIT 0",  # f4a100000028
    "SELECT clinic_id, clinic_name, npi, npi_name, npi_kind, npi_speciality, npi_address, terms_version, user_id, "
    "signer_name, signer_email, signer_role, ip_address, user_agent, given_at "
    "FROM eligibility_permissions LIMIT 0",  # f4a100000028
    "SELECT subject_key FROM user_notifications LIMIT 0",  # f4a100000028
    # The day a coverage was verified, owed to the dental system (f4a100000029).
    "SELECT coverage_ref, write_back, write_due_at, write_tries, written_at FROM eligibility_checks LIMIT 0",
)

# The database's own refusals the code relies on (f4a100000004 adds only these, no table or
# column): without them, two registrations of the same clinic, or two invites of the same
# person, sent at the same moment both go in. {table: index names}
REQUIRED_INDEXES = {
    "registered_clinics": ("uq_dso_clinic_number", "uq_standalone_clinic_name"),
    "member_invites": ("uq_pending_dso_invite", "uq_pending_clinic_invite"),
    "wallets": ("uq_wallet_address",),  # a wallet's address, never two alike (f4a100000019)
    # One check waits per visit, and FumiSync's own check of a visit is one per day and patient (f4a100000027).
    "eligibility_checks": ("uq_eligibility_checks_waiting", "uq_eligibility_checks_own"),
}
# Not here: the dashboard's two appointment indexes (f4a100000020) only make it faster.


def _index_names(connection, table: str) -> set[str]:
    """Every index on the table, by name. SQLAlchemy's SQLite reader skips an index on an
    expression, so SQLite's own catalog is read instead."""
    if connection.dialect.name == "sqlite":
        rows = connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?",
                                          (table,))
        return {row[0] for row in rows}
    return {index["name"] for index in inspect(connection).get_indexes(table)}


def _missing_indexes(connection) -> list[str]:
    missing = []
    for table, names in REQUIRED_INDEXES.items():
        present = _index_names(connection, table)
        missing += [name for name in names if name not in present]
    return missing


async def ping_db(*, check_schema=False) -> tuple[bool, str]:
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            if check_schema:
                # Check that the database has what this code reads, not that it is on one exact
                # revision: a newer, additive migration then never makes running code "not
                # ready", so migrations can always run before the deploy that needs them.
                for probe in REQUIRED_SCHEMA:
                    try:
                        await conn.execute(text(probe))
                    except SQLAlchemyError:
                        return False, "Database schema upgrade required"
                missing = await conn.run_sync(_missing_indexes)
                if missing:
                    logger.warning("Database schema upgrade required: indexes missing: %s", ", ".join(missing))
                    return False, "Database schema upgrade required"
        return True, "DB connection OK"

    except (SQLAlchemyError, OSError) as e:
        return False, f"DB check failed ({e.__class__.__name__})"
