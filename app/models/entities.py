from sqlalchemy import Column, String, Integer, DateTime, Text, func, ForeignKey, UniqueConstraint, Date, BigInteger, Boolean, CheckConstraint, Enum, text
from sqlalchemy import event
from sqlalchemy.orm import column_property, relationship, Mapped, mapped_column, object_session
from datetime import datetime, date
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy import Index, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import JSON, UUID
from typing import Any, Optional
from app.domain.wallet_address import new_address
from app.infrastructure.database import Base
from datetime import datetime
import uuid
import enum


class Autoid():
    @declared_attr
    def id(cls):
        return Column(
            UUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
            index=True,
            unique=True,
            nullable=False,
        )



class ScopeType(str, enum.Enum):
    DSO = "dso"
    CLINIC = "clinic"


class RoleType(str, enum.Enum):
    ADMIN = "admin"
    MANAGER = "manager"
    STAFF = "staff"


class SyncDirection(str, enum.Enum):
    CRM_TO_OD = "crm_to_od"
    OD_TO_CRM = "od_to_crm"


class SyncStatus(str, enum.Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    RETRYING = "retrying"
    PROCESSED = "processed"
    FAILED = "failed"


class SyncFailureSource(str, enum.Enum):
    NONE = "none"
    CUSTOMER_CONFIGURATION = "customer_configuration"
    OPEN_DENTAL = "open_dental"
    CRM = "crm"
    WEBHOOK = "webhook"
    INTERNAL = "internal"
    UNKNOWN = "unknown"



class WalletType(str, enum.Enum):
    DSO_TREASURY = "dso_treasury"
    CLINIC = "clinic"



class WalletStatus(str, enum.Enum):
    PENDING ="pending"
    ACTIVE = "active"
    DISABLED = "disabled"
    FAILED ="failed"



class WalletAuthorizationStatus(str, enum.Enum):
    NOT_STARTED = "not_started"
    PENDING = "pending"
    AUTHORIZED = "authorized"
    REVOKED = "revoked"
    FAILED = "failed"



class PaymentProvider(str, enum.Enum):
    TOROFORGE =  "toroforge"
    STRIPE ="stripe"
    INTERNAL = "internal"


class SubscriptionStatus(str, enum.Enum):
    TRAILING ="trailing"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    UNPAID = "unpaid"
    CANCELLED = "cancelled"


class BillingCycle(str, enum.Enum):
    MONTHLY = "monthly"
    YEARLY = "yearly"



class BillingPlanCode(str, enum.Enum):
    STARTER = "starter"
    BRONZE = "bronze"
    PREMIUM = "premium"



class UsageFeatureCode(str, enum.Enum):
    MESSAGING = "messaging"
    ELIGIBILITY = "eligibility"
    TICKET_AUTOMATION = "ticket_automation"
    SYNC_OVERAGE = "sync_overage"


class UsageBillingStatus(str, enum.Enum):
    PENDING = "pending"
    CHARGED = "charged"
    FAILED = "failed"
    REFUNDED = "refunded"
    WAIVED ="waived"


class DailySyncAggregationStatus(str, enum.Enum):
    PENDING ="pending"
    CHARGED = "charged"
    FAILED = "failed"
    NO_OVERAGE = "no_overage"



class LedgerEntryType(str, enum.Enum):
    TOP_UP = "top_up"
    TRANSFER_OUT = "transfer_out"
    TRANSFER_IN = "transfer_in"
    SUBSCRIPTION_CHARGE = "subscription_charge"
    USAGE_CHARGE = "usage_charge"
    REFUND = "refund"
    ADJUSTMENT = "adjustment"


class LedgerDirection(str, enum.Enum):
    DEBIT = "debit"
    CREDIT = "credit"


class LedgerStatus(str, enum.Enum):
    PENDING = "pending"
    POSTED = "posted"
    FAILED = "failed"
    REVERSED = "reversed"


class WalletTransferStatus(str, enum.Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class PaymentTransactionStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"





class Users(Base, Autoid):
    __tablename__ = "users"
    # The person's full name, as emails and team lists show it (schemas.api.full_name_value).
    full_name = Column(String, nullable=False)
    email = Column(String, nullable=False, unique=True)
    password = Column(String, nullable=False)
    google_sub: Mapped[Optional[str]] = mapped_column(String, nullable=True, unique=True, index=True)
    auth_provider: Mapped[str] = mapped_column(String, nullable=False, default="local", server_default="local")
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    refresh_jti: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
        index=True,
    )
    deactivated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    clinics = relationship("RegisteredClinics", back_populates="owner",foreign_keys="RegisteredClinics.owner_id", cascade="all, delete")
    dsos = relationship("Dso", back_populates="user", cascade="all, delete")


class Dso(Base, Autoid):
    __tablename__ = "Dsos"
    name: Mapped[str] = mapped_column(String, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # The DSO's clinics share one dental-system database (owner, 2026-12-08): its changes are sent
    # once for all of them (dso_practice_feeds) and each goes to its own clinic's CRM.
    shares_practice_database: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                           server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    clinics = relationship("RegisteredClinics", back_populates="dso", cascade="all, delete")
    user = relationship("Users", back_populates="dsos")

    __table_args__ = (
        UniqueConstraint("user_id", name="uq_dso_user_id"),
    )


class RegisteredClinics(Base, Autoid):
    __tablename__ = "registered_clinics"
    crm_type: Mapped[str] = mapped_column(String, nullable=False)
    clinic_name: Mapped[str] = mapped_column(String, nullable=False)
    clinic_number: Mapped[int] = mapped_column(Integer, nullable=False)
    clinic_timezone: Mapped[str] = mapped_column(String, nullable=False)
    # The keys, the CRM location and the webhook secret live in clinic_integrations
    # (f4a100000007). Their old columns here are no longer read or written; a later migration
    # drops them.
    operatory_calendar_map: Mapped[Optional[dict[str, list[dict[str, Any]]]]] = mapped_column(JSON, nullable=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="CASCADE"), nullable=True, index=True)
    last_webhook_auth_failed_at: Mapped[Optional[datetime]] = mapped_column(
    DateTime(timezone=True),nullable=True)
    webhook_auth_failure_count: Mapped[int] = mapped_column(Integer, nullable=False,default=0, server_default="0")
    od_health_status: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    od_health_reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    od_health_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # While OpenDental is not answering, this clinic's line of CRM events waits until
    # this time and then tries again. Cleared by the first OpenDental call that works.
    sync_paused_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # After the dental system rejects the clinic's keys: how many 10-minute checks have
    # failed since. At KEY_CHECKS the line stops checking and waits for new keys.
    practice_key_checks: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    crm_health_status: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    crm_health_reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    crm_health_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_disabled: Mapped[bool] = mapped_column(Boolean, nullable= False, default=False, server_default="false", index=True)    
    disabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    disabled_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True),ForeignKey("users.id", ondelete="SET NULL"),nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    dso = relationship("Dso", back_populates="clinics")
    owner = relationship("Users", back_populates="clinics", foreign_keys=[owner_id])
    patients = relationship("Patients", back_populates="clinic", cascade="all, delete")
    appointments = relationship("Appointments", back_populates="clinic", cascade="all, delete")
    # Loaded with the clinic, in one more query for all the clinics a query returns, so the
    # keys are there wherever the clinic is (an async session cannot load them later).
    integrations = relationship("ClinicIntegrations", back_populates="clinic", lazy="selectin",
                                cascade="all, delete-orphan", passive_deletes=True)

    # Registration checks these before inserting; the database makes them hold when two
    # registrations race (f4a100000004). Each covers one kind of clinic only.
    __table_args__ = (
        Index("uq_dso_clinic_number", "dso_id", "clinic_number", unique=True,
              postgresql_where=text("dso_id IS NOT NULL")),
        Index("uq_standalone_clinic_name", "owner_id", "clinic_name", unique=True,
              postgresql_where=text("dso_id IS NULL")),
    )

    def connection(self, kind: str) -> "ClinicIntegrations | None":
        """The clinic's connection of this kind ("practice" or "crm"), or None if it has none."""
        return next((item for item in self.integrations if item.kind == kind), None)


# The DSO whose one dental-system database the clinic shares with the DSO's other clinics; None
# when its database is its own (Dso.shares_practice_database, owner 2026-12-08). Read from the DSO
# in the same SELECT as the clinic, never stored twice: switching the DSO's answer changes it for
# every clinic read after. The OpenDental client paces its calls by database with it.
# Kept when the clinic is saved (expire_on_flush=False): expired, the next read of it would be a
# query, which async code cannot make from a plain attribute. Read it with shared_database_of().
RegisteredClinics.shared_database_of = column_property(
    select(Dso.id).where(Dso.id == RegisteredClinics.dso_id, Dso.shares_practice_database.is_(True))
    .correlate_except(Dso).scalar_subquery(), expire_on_flush=False)


def shared_database_of(clinic) -> "uuid.UUID | None":
    """RegisteredClinics.shared_database_of as read with the clinic, never querying: None for a
    clinic not read from the database (one just made)."""
    state = sa_inspect(clinic, raiseerr=False)
    if state is None:  # not a mapped object (a test's stand-in)
        return getattr(clinic, "shared_database_of", None)
    return state.dict.get("shared_database_of")


class ClinicIntegrations(Base, Autoid):
    """One of a clinic's connections: its dental system (kind "practice") or its CRM ("crm").

    One row per kind, so another CRM or dental system is a new provider name and new
    credential names, not new columns. credentials holds the provider's private values by
    name, each encrypted on its own (services.clinic_connections lists the names). Saved keys
    are never sent back: the settings page shows only who changed them and when.

    The webhook secret is the CRM's: its workflow sends it with every webhook. Only the
    current one works: a rotation stops the old one at once (services.clinic_settings).

    The dental system's own changes (services.practice_changes) use the practice row only: the
    computer that sends them, typed by the clinic; when the clinic's first load finished (nothing
    is sent before, owner 2026-12-08); and what FumiSync last saw of the sending.
    """
    __tablename__ = "clinic_integrations"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    credentials: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
    account_ref: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # GoHighLevel's location id
    webhook_secret: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    keys_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    keys_changed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    secret_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    secret_changed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    computer_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # sends the dental system's changes
    first_load_done_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    changes_connected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    changes_problem: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    changes_check_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_change_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # The dental system owes its changes from this moment: what FumiSync sets up starts here. The
    # first load's end, then each time the system confirms it sends; cleared by a deliberate stop.
    changes_owed_from: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Switched back on (owner, 2026-12-09): the dental system sends again every change since this
    # moment, when the clinic was switched off. What it sent while the clinic was off was turned
    # away, so whatever sending is there is stopped first and made again from here
    # (practice_changes.connect). Cleared once the system confirms it.
    changes_resend_from: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # A dental system that books with a dentist (Dentrix, Eaglesoft and Dentrix Enterprise, through
    # NexHealth): the dentist each CRM calendar books with, {calendar id: the system's dentist id},
    # chosen by the clinic on its settings page (f4a100000022). None for the others.
    dentists: Mapped[Optional[dict[str, int]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    clinic = relationship("RegisteredClinics", back_populates="integrations")

    __table_args__ = (
        UniqueConstraint("clinic_id", "kind", name="uq_clinic_integration_kind"),
    )



class DsoPracticeFeed(Base, Autoid):
    """A DSO's shared dental-system database, sending its changes once for all its clinics
    (services.shared_practice_changes; owner, 2026-12-08).

    The computer that sends them is the DSO's, typed once. Each clinic keeps its own keys: the
    sending is set up with one clinic's (sender_clinic_id), and moved to another's when that
    clinic is switched off or its keys change. Each change goes to the clinic its clinic number
    names, once that clinic's first load is finished. The rest mirrors a clinic's own sending
    (clinic_integrations): its state, and where changes are owed from.
    """
    __tablename__ = "dso_practice_feeds"
    dso_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)  # the dental system, e.g. "opendental"
    computer_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    sender_clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="SET NULL"), nullable=True)
    changes_connected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    changes_problem: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    changes_check_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_change_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    changes_owed_from: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("dso_id", name="uq_dso_practice_feed"),
    )


class PracticeSendingCleanup(Base, Autoid):
    """What a clinic's old dental-system keys set up, still to be stopped with them
    (services.practice_cleanups; Codex review, 2026-12-09).

    Written in the same commit as the new keys, and removed once the stop is done: should the
    dental system be down when the keys change, the old keys are still here to stop it later.
    Only those keys can: a sending belongs to the key that made it.
    """
    __tablename__ = "practice_sending_cleanups"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False, index=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)  # where the old keys' sending delivers
    keys: Mapped[str] = mapped_column(Text, nullable=False)  # the old keys, encrypted (encrypt_json_secret)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_try_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)  # None: now
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ClinicFirstLoad(Base, Autoid):
    """A clinic's start (services.first_load; owner, 2026-12-09): its keys are tested first, then
    its dental system's appointments of the coming 60 days are copied to its CRM, then the
    dental system sends its changes.

    Saved with the clinic, in the same commit: should the worker's job be lost, the sweep finds
    it. stage: testing_keys (test_at: when), keys_wrong (a system said a key is not correct: new
    keys start it again), loading (read_at: when the appointments were read), done.
    """
    __tablename__ = "clinic_first_loads"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False, unique=True)
    stage: Mapped[str] = mapped_column(String, nullable=False, default="testing_keys", server_default="testing_keys")
    test_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Since when no test could be made (a system did not answer): the clinic is told after an hour.
    untested_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    problem: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # what holds it, as told to the clinic
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    appointments: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # read in its days
    queued: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # of those, joined the clinic's line
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # Read in its days, but not in a shape FumiSync can read: left out, so not copied (f4a100000023).
    unreadable: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)



class PracticeInstall(Base, Autoid):
    """A clinic whose dental system is reached through a program installed on its server
    (Dentrix, Eaglesoft, Dentrix Enterprise: app.domain.dental_systems), and how far its install
    has come (f4a100000022). One per such clinic, made when it registers.

    installer: who installs the program, as the clinic chose (clinic_it or fumisync); Dentrix
    Enterprise's is installed by our install partner's team with the clinic's IT. The IT contact is who
    FumiSync's team works with. FumiSync's team saves the install key once it has one
    (tools.installed_systems), and books a session when the clinic asks for one; the clinic's
    keys (where the program is found) are saved on its practice connection once it is linked.

    subdomain and location_id: where the clinic is in NexHealth, copied from those keys when it is
    linked, so a webhook message (which names both) finds its clinic. Neither is a secret.
    subscribed_at: when the practice's webhook subscriptions were last made (owner, 2026-12-16:
    its changes and our bookings' results come by webhook).
    """
    __tablename__ = "practice_installs"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False, unique=True)
    installer: Mapped[str] = mapped_column(String(20), nullable=False)
    it_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    it_email: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    it_phone: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    install_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # encrypted
    key_saved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    key_emailed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    session_asked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    session_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    linked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    subdomain: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    location_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    subscribed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("installer IN ('clinic_it', 'fumisync')", name="ck_practice_install_installer"),
        UniqueConstraint("subdomain", "location_id", name="uq_practice_install_location"),
    )


class PracticeWrite(Base, Autoid):
    """A booking or a change FumiSync sent to a dental system that writes it later (Dentrix,
    Eaglesoft, Dentrix Enterprise: the program on the clinic's server writes what NexHealth accepted,
    on its next cycle), until the system says it is written or that it is not (f4a100000022).

    kind: create (a new booking) or change (a move or a cancel). apt_num: the system's id for the
    appointment (NexHealth's). sent: what was sent, to know the system's answer and to send a
    change again: {"start": "...", "end": "...", "chair": 3, "cancelled": false}, no patient
    details; a change also the appointment as it stood just before ("before", the same keys); a
    booking being sent again what it is booked from ("rebook", encrypted) and how FumiSync's cancel
    of it went ("cancel": asked, then confirmed, or refused; undone once the system showed the
    booking active again); and since when the system has said it has no such appointment
    ("missing"). starts_at: when the visit starts (UTC), a booking's as the system last showed it:
    the system drops a write not done by then.
    state: pending (waiting for the system's word), resend (it said not written: sent once more
    by the sweep), check (its word may have been missed: read until known), review (a read could
    not tell, a day past its visit's time: left to the clinic's team, its word still settles it),
    written, failed. resends: how many times it was sent again (at most
    practice_writes.RESENDS). replaced: the id of the booking this one was sent again in place of.
    sent_at: when it was (last) sent, from the moment sending began. answered_at: when the newest
    word it took happened, as the system dates it (f4a100000023): a word dated before it was sent
    is about an earlier write, and one not after this is a repeat (review, 2026-12-16).
    older_unanswered: how many older writes of the same appointment it replaced before their word
    came, so whose word may still come (f4a100000025): while there are, a failure may be theirs,
    and it is never failed on one; it is sent again, which clears it (review, 2026-12-16). turn_at: its last
    turn at being sent again, whether it was sent, tried, or its clinic busy (f4a100000025), so
    every clinic takes its turn.
    """
    __tablename__ = "practice_writes"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    sync_log_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("appointment_sync_logs.id", ondelete="SET NULL"), nullable=True)
    appointment_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    apt_num: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sent: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    resends: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    replaced: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    answer: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    settled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    answered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    older_unanswered: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    turn_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Once it was sent again to be sure (older words still to come), a word dated up to this moment
    # may still be an older write's, delayed: it never fails the write (f4a100000025).
    doubt_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN ('create', 'change')", name="ck_practice_write_kind"),
        CheckConstraint("state IN ('pending', 'resend', 'check', 'review', 'written', 'failed')", name="ck_practice_write_state"),
        Index("ix_practice_writes_clinic_apt", "clinic_id", "apt_num"),
        Index("ix_practice_writes_open", "state", "sent_at",
              postgresql_where=text("state IN ('pending', 'resend')")),
    )


class PracticeWriteAnswer(Base, Autoid):
    """What the dental system said of a write before FumiSync had saved it (f4a100000023; review,
    2026-12-16): the clinic's server can write a booking before FumiSync has noted it Pending, and
    its word would be lost. Kept an hour (practice_writes.KEEP), until the write it answers takes it.

    kind: create or change, as PracticeWrite. result: complete, failed, timed_out or incomplete;
    None for an appointment_updated that only shows the appointment. shown: the appointment as the
    word showed it, only what it is read by (start_time, end_time, operatory_id, cancelled), no
    patient details. happened_at: when it happened, as the system dates it (None: not said).
    """
    __tablename__ = "practice_write_answers"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    apt_num: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    result: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    shown: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    happened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN ('create', 'change')", name="ck_practice_write_answer_kind"),
        Index("ix_practice_write_answers_clinic_apt", "clinic_id", "apt_num", "kind"),
        Index("ix_practice_write_answers_received", "received_at"),
    )


class QuarantinedRow(Base, Autoid):
    """A row a dental system sent that FumiSync could not read, held for our team instead of dropped
    (f4a100000024; owner, 2026-12-16): from Open Dental's webhook, NexHealth's, or a first load.
    Saved before the delivery is answered, so it is never lost; replayed through the same intake once
    the reader is fixed (services.quarantine, tools.quarantine).

    Whose: clinic_id, or dso_id for a row of a DSO's shared database whose clinic could not be read,
    or neither for a NexHealth message that does not say which practice it is for. source: changes
    (a webhook's or a read's change), message (a whole NexHealth message), first_load.
    payload: the row, encrypted; removed (NULL) once it is settled. reason: why it could not be read,
    in FumiSync's words only, never the row's values. fingerprint: whose it is and what it says,
    hashed: a copy sent again adds to copies instead of a second row.
    state: held (waiting for our team), replaying (sent through the intake; its changes are in the
    line, event_ids), recovered (they went through), expired (kept as long as allowed:
    settings.quarantine_keep_days), dropped (our team, or a first load started again).
    """
    __tablename__ = "quarantined_rows"
    clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=True)
    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="CASCADE"), nullable=True)
    source: Mapped[str] = mapped_column(String(12), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    state: Mapped[str] = mapped_column(String(12), nullable=False, default="held", server_default="held")
    copies: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    event_ids: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    # A first load's row: which load read it. One started again reads every appointment anew.
    first_load_read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    escalated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    replayed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    settled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("state IN ('held', 'replaying', 'recovered', 'expired', 'dropped')",
                        name="ck_quarantined_row_state"),
        CheckConstraint("source IN ('changes', 'message', 'first_load')", name="ck_quarantined_row_source"),
        # Only a NexHealth message may name no practice of ours.
        CheckConstraint("clinic_id IS NOT NULL OR dso_id IS NOT NULL OR source = 'message'",
                        name="ck_quarantined_row_whose"),
        # Settled: nothing of the row is kept.
        CheckConstraint("state IN ('held', 'replaying') OR payload IS NULL", name="ck_quarantined_row_settled"),
        Index("uq_quarantined_rows_open_fingerprint", "fingerprint", unique=True,
              postgresql_where=text("state IN ('held', 'replaying')")),
        Index("ix_quarantined_rows_state_expires", "state", "expires_at"),
        Index("ix_quarantined_rows_clinic", "clinic_id"),
        Index("ix_quarantined_rows_dso", "dso_id"),
    )


class ClinicInsurer(Base, Autoid):
    """An insurer as one clinic's dental system has it, and which of the clearinghouse's insurers it
    is (f4a100000026; services.eligibility.insurers, app.domain.insurers).

    An eligibility question names its insurer by the clearinghouse's id, which the dental system
    does not hold. Each of a clinic's carriers is looked up once and kept here, so the next patient
    with the same insurer costs no search, and a carrier FumiSync could not place is asked of the
    clinic once, not at every visit. No patient is named in it.

    carrier_ref: the dental system's own id for the carrier. carrier_name, carrier_payer_id: its
    name and electronic id there when it was looked up; when either differs, it is looked up again.
    state: matched; to_choose (several could be it, or none surely: offered holds the nearest for a
    person to choose from); not_found (the clearinghouse returned nothing).
    matched_by: id, name, or person (chosen_by: who). payer_ref: the clearinghouse's own reference,
    which never changes; payer_id: the id a question names it by; payer_checks: whether the
    clearinghouse can carry checks to it (supported, needs_enrolment, not_supported).
    """
    __tablename__ = "clinic_insurers"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    carrier_ref: Mapped[str] = mapped_column(String(40), nullable=False)
    carrier_name: Mapped[str] = mapped_column(String(200), nullable=False)
    carrier_payer_id: Mapped[str] = mapped_column(String(40), nullable=False, default="", server_default="")
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    matched_by: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    payer_ref: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    payer_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    payer_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    payer_checks: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    offered: Mapped[Optional[list[dict[str, str]]]] = mapped_column(JSON, nullable=True)
    looked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    chosen_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("clinic_id", "carrier_ref", name="uq_clinic_insurer_carrier"),
        CheckConstraint("state IN ('matched', 'to_choose', 'not_found')", name="ck_clinic_insurer_state"),
        # Matched: the insurer a question names is there.
        CheckConstraint("state <> 'matched' OR (payer_ref IS NOT NULL AND payer_id IS NOT NULL)",
                        name="ck_clinic_insurer_matched"),
    )


class ClinicEligibility(Base, Autoid):
    """A clinic's insurance eligibility checks: whether they are on, and how they run
    (f4a100000027; services.eligibility.checks). No row: the clinic never switched them on.

    enabled: checks may be made for this clinic at all, under its own NPI (npi): an insurer only
    answers a practice it knows. automatic: FumiSync checks each visit by itself, once
    (domain.check_timing); otherwise only when a person asks. check_hour: the hour of the clinic's
    own morning (6, 7 or 8) at which the next working day's visits are checked.

    What the team chose on the settings page (f4a100000028; services.eligibility.settings):
    write_back: the day of a check is also written to the patient's plan in the dental system,
    where that system takes it. bell: every team member gets a notice in the app for a visit that
    needs fixing (services.eligibility.notices). morning_email: the clinic's managers are emailed
    in the morning on days with something to fix; emailed_on is the clinic's own day that was
    last decided for, so each morning is decided once.
    """
    __tablename__ = "clinic_eligibility"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    automatic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    npi: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    check_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=7, server_default="7")
    write_back: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    bell: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    morning_email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    emailed_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("clinic_id", name="uq_clinic_eligibility_clinic"),
        # On: the NPI every question is asked under is there.
        CheckConstraint("NOT enabled OR npi IS NOT NULL", name="ck_clinic_eligibility_npi"),
        CheckConstraint("check_hour IN (6, 7, 8)", name="ck_clinic_eligibility_hour"),
    )


class EligibilityPermission(Base, Autoid):
    """A clinic's admin allowed FumiSync to check its patients' insurance under one NPI: the
    proof, kept as it was then (f4a100000028; services.eligibility.settings).

    Insurers treat every check as coming from the clinic itself, so none is sent without this.
    One row per clinic, NPI and version of the eligibility terms (app.domain.agreements):
    switching checks off and on again asks nothing new; another NPI, or new terms, does.

    npi_name, npi_kind, npi_speciality, npi_address: what the national registry showed for the
    number when the admin agreed (app.domain.npi.Registered). clinic_name, signer_name,
    signer_email, signer_role: copied as they were, so the proof reads the same after any rename.

    Ids are kept without foreign keys, as in agreement_acceptances: the proof outlives a removed
    person or clinic. Rows are final: the app never changes or deletes one, and neither does the
    database."""
    __tablename__ = "eligibility_permissions"

    clinic_id = Column(UUID(as_uuid=True), nullable=False)
    clinic_name: Mapped[str] = mapped_column(String, nullable=False)
    npi: Mapped[str] = mapped_column(String(10), nullable=False)
    npi_name: Mapped[str] = mapped_column(String, nullable=False)
    npi_kind: Mapped[str] = mapped_column(String(12), nullable=False)  # organisation | individual
    npi_speciality: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    npi_address: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    terms_version: Mapped[str] = mapped_column(String(20), nullable=False)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    signer_name: Mapped[str] = mapped_column(String, nullable=False)
    signer_email: Mapped[str] = mapped_column(String, nullable=False)
    signer_role: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    given_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("npi_kind IN ('organisation', 'individual')", name="ck_eligibility_permission_kind"),
        # The clinic allows each number once under each version of the terms.
        UniqueConstraint("clinic_id", "npi", "terms_version", name="uq_eligibility_permission"),
    )


@event.listens_for(EligibilityPermission, "before_update")
@event.listens_for(EligibilityPermission, "before_delete")
def _permission_rows_are_final(mapper, connection, row):
    session = object_session(row)
    if session is None or session.is_modified(row) or row in session.deleted:
        raise AuditRowsAreFinal("eligibility_permissions rows are final: they cannot be changed or deleted")


class EligibilityCheck(Base, Autoid):
    """One eligibility check: whether a patient's dental insurance covers a visit, asked of the
    insurer once (f4a100000027; services.eligibility.checks, domain.check_timing).

    Only the result is kept: no member ID, no date of birth, no benefits. A patient is named by
    the visit (appointment_id) and FumiSync's own row for them (patient_id), by the dental system's
    own id (patient_ref), or, for someone not in the dental system yet, by the name a person typed
    (person_name).

    patient_id: who a visit's check is about. A visit can be given to another patient (a booking
    that had not reached the dental system yet takes the new one): what an insurer said of the
    first says nothing of the second, so a visit only stands by the checks of the patient it is
    for now (domain.check_standing.is_about), and the list of every check names who was asked
    about, not who the visit went to afterwards.

    kind: visit (about one appointment, on visit_on) or quick (a person asked about someone with
    no visit; asked about today). asked_by: who pressed the button; nobody when FumiSync checked by
    itself, which it does once per visit, day and patient. own_turn: which of its own checks of
    that visit, day and patient this is, 0 for the first; a second is made only when the first no
    longer speaks for the day (the visit moved away, was found fine there, and came back:
    domain.check_standing).
    state: due (waiting for due_at; asking_until is set while one worker is on it, so no other
    takes it), done, or dropped (never asked: the visit was cancelled or moved first).
    attempts, first_tried_at: the tries so far; an insurer that does not answer is asked again for
    a while (check_timing.retry_at), and outcome then says no_answer while the row is still due.
    outcome, reason, whose, starts_on, ends_on: the finding (domain.eligibility.Finding), or
    no_insurance (no dental plan on file), or self_pay (a person said the patient pays themselves).
    insurer_name: the insurer as the clinic's team typed it; holder: who holds the plan, seen from
    the patient (self, spouse, child, other_adult, other).
    reference: the clearinghouse's id for the check; charged: whether it billed FumiSync for it.
    fingerprint: a keyed hash of the question, kept only where the insurer itself answered: the
    same question inside two days counts this answer instead of being paid for again, and
    counted_from on that later check names this one.
    checked_at: when the insurer answered (the first answer's time on a check that counts an
    earlier one), or when FumiSync settled a check nobody had to be asked for.

    Writing the day back to the dental system (f4a100000029; services.eligibility.write_back), for
    a check the insurer answered "covered": coverage_ref is the dental system's id for the patient
    on the plan that was asked about (not the member ID). write_back: owed (to be written at
    write_due_at; a worker on it moves that forward, so no other takes it), written (at
    written_at), or not_written (the clinic switched it off, the system no longer has the plan, or
    it did not answer for too long). Empty: nothing to write. write_tries: the tries so far.
    """
    __tablename__ = "eligibility_checks"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    appointment_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True)
    patient_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("patients.id", ondelete="SET NULL"), nullable=True)
    patient_ref: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    person_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    visit_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    asked_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    own_turn: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    state: Mapped[str] = mapped_column(String(8), nullable=False)
    due_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    asking_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    first_tried_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    whose: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    starts_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    ends_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    insurer_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    holder: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    reference: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    charged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    counted_from: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eligibility_checks.id", ondelete="SET NULL"), nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    coverage_ref: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    write_back: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    write_due_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    write_tries: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    written_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN ('visit', 'quick')", name="ck_eligibility_check_kind"),
        CheckConstraint("state IN ('due', 'done', 'dropped')", name="ck_eligibility_check_state"),
        CheckConstraint("outcome IS NULL OR outcome IN ('covered', 'not_covered', 'to_fix', 'unsure', 'no_answer', "
                        "'not_checked', 'no_insurance', 'self_pay')", name="ck_eligibility_check_outcome"),
        CheckConstraint("state <> 'due' OR due_at IS NOT NULL", name="ck_eligibility_check_due"),
        CheckConstraint("state <> 'done' OR (outcome IS NOT NULL AND checked_at IS NOT NULL)",
                        name="ck_eligibility_check_done"),
        CheckConstraint("write_back IS NULL OR write_back IN ('owed', 'written', 'not_written')",
                        name="ck_eligibility_check_write_back"),
        CheckConstraint("write_back IS NULL OR write_back <> 'owed' OR "
                        "(write_due_at IS NOT NULL AND coverage_ref IS NOT NULL)", name="ck_eligibility_check_write_owed"),
        # The worker's question: which checks are due now.
        Index("ix_eligibility_checks_due", "due_at", postgresql_where=text("state = 'due'")),
        # And which days are owed to a dental system now.
        Index("ix_eligibility_checks_write_due", "write_due_at", postgresql_where=text("write_back = 'owed'")),
        # One check waits per visit: a second press of Check finds the first.
        Index("uq_eligibility_checks_waiting", "appointment_id", unique=True, postgresql_where=text("state = 'due'")),
        # FumiSync checks a visit by itself once per day it is on, for the patient it is for: two
        # runs planning it keep one, and a visit given to another patient gets that patient's own.
        # own_turn: a check owed again for the same day (the first one was undone) is a new one,
        # and two runs planning that one keep one too.
        Index("uq_eligibility_checks_own", "appointment_id", "visit_on", "patient_id", "own_turn", unique=True,
              postgresql_where=text("asked_by IS NULL AND state <> 'dropped'")),
        Index("ix_eligibility_checks_appointment", "appointment_id", "created_at"),
        # An answer that counts for the same question asked again.
        Index("ix_eligibility_checks_answer", "clinic_id", "fingerprint", "checked_at",
              postgresql_where=text("fingerprint IS NOT NULL")),
    )


class Patients(Base, Autoid):
    __tablename__ = "patients"
    FName = Column(String, nullable=True)
    LName = Column(String, nullable=True)
    Gender = Column(String, nullable=False)
    phone = Column(String, nullable=False)
    email = Column(String, nullable=True)
    # The dental system's patient id. BIGINT (f4a100000022): NexHealth's ids are 64-bit.
    pat_num: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    contact_id = Column(String, nullable=False)
    contact_id_hash = Column(String, nullable=True, index=True)
    clinic_id = Column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    clinic = relationship("RegisteredClinics", back_populates="patients")
    appointments = relationship("Appointments", back_populates="patient", cascade="all, delete")

    __table_args__ = (
        UniqueConstraint("clinic_id", "pat_num", name="uq_clinic_patnum"),
        UniqueConstraint("clinic_id", "contact_id_hash", name="uq_clinic_contactid_hash"),
    )


class Appointments(Base, Autoid):
    __tablename__ = "appointments"
    # The dental system's appointment id. BIGINT (f4a100000022): NexHealth's are past 1.8 billion.
    AptNum: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    event_id: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    previous_status: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    status_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    start_time: Mapped[str] = mapped_column(String, nullable=False)
    end_time: Mapped[str] = mapped_column(String, nullable=False)
    date: Mapped[str] = mapped_column(String, nullable=False)
    calendar_id: Mapped[str] = mapped_column(String, nullable=False)
    commslog_done: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    popups_done: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    # When the newest CRM event applied to this appointment arrived. An older event that
    # runs later (after a retry, say) is skipped instead of undoing the newer change.
    last_event_received_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Keyed hash of the CRM note last written to OpenDental (never the text itself), so a
    # changed note is sent, and an unchanged one is not sent again.
    note_hash: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Why a Broken appointment broke, as the dental system said: "no_show" or "cancelled"
    # (app.domain.appointment_status); None when it did not say, or the appointment is not Broken.
    broken_kind: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # For the dashboard (f4a100000020). Where the visit was first booked: BOOKED_IN_CRM (marketing)
    # or BOOKED_IN_PRACTICE (the front desk), app.domain.appointment_status; None when not known
    # (both systems already had it at the clinic's first load, or it was saved before this column).
    booked_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # When it was booked: the dental system's own entry time when it says, otherwise when the
    # booking reached FumiSync. None: not known.
    booked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # How many times its time changed after it was booked, in either system.
    times_moved: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # The patient's first visit: the dental system marks it (OpenDental's IsNewPatient), or FumiSync
    # added the patient to the dental system for this booking. None: not said.
    new_patient: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    clinic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    pat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("patients.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    clinic = relationship("RegisteredClinics", back_populates="appointments")
    patient = relationship("Patients", back_populates="appointments")

    __table_args__ = (
        UniqueConstraint("clinic_id", "AptNum", name="uq_clinic_AptNum"),
        UniqueConstraint("clinic_id", "event_id", name="uq_clinic_eventid"),
        # The dashboard reads a clinic's visits by day, and its bookings by when they were made.
        Index("ix_appointments_clinic_date", "clinic_id", "date"),
        Index("ix_appointments_clinic_booked_at", "clinic_id", "booked_at"),
    )


class InboundEvent(Base, Autoid):
    __tablename__ = "inbound_events"

    clinic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    # Where the change came from: "crm" (a CRM webhook, for the dental system) or "practice"
    # (the dental system's webhook, for the CRM); the kinds of clinic_connections.
    origin: Mapped[str] = mapped_column(String, nullable=False, default="crm", server_default="crm")
    # The clinic's CRM. A CRM event's payload is in this CRM's shape; a dental-system event's
    # is in the clinic's dental system's (its practice connection's provider).
    crm_type: Mapped[str] = mapped_column(String, nullable=False)
    event_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    contact_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    job_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Each clinic's waiting events form a line, worked through oldest first
    # (app/services/clinic_line.py). Waiting: queued, waiting, retrying, needs_attention and
    # processing (only left behind by a worker that died). Done: processed, superseded, and
    # retired (closed unsent: the old events migration f4a100000018 retired, never sent).
    # Dead: retries used up, kept until replayed. An event joins the line as queued in the
    # same commit that saves it, and stays there even if its job cannot be queued. No event
    # is dropped for its age; tools.sync_line status reports any other status.
    processing_status: Mapped[str] = mapped_column(String, nullable=False, default="received", server_default="received",)
    # Failed attempts that count toward the retry limit. Waiting for OpenDental to come
    # back, or for a timed-out booking to be checked, does not count.
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0",)
    failure_reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),)
    processed_at: Mapped[Optional[datetime]] = mapped_column( DateTime(timezone=True), nullable=True,)
    # The sync log this event updates (identical payloads share one). No foreign key:
    # sync logs already point back here, and two tables pointing at each other complicate
    # creating and deleting rows.
    sync_log_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    # A retrying or waiting event is not picked up again before this time.
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # The open problem keeping this event from OpenDental, while it needs attention.
    alert_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sync_alerts.id", ondelete="SET NULL"), nullable=True)
    # When our team resent it from the dead queue (tools.sync_line replay). A resent change is
    # bulk work: its calls to the dental system wait for turns no live change wants.
    replayed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # One of the clinic's first-load appointments (services.first_load), not a change: the line
    # takes it after the clinic's live changes, as bulk work, with the CRM's automations off.
    first_load: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
    Index(
        "ix_inbound_events_clinic_received_at",
        "clinic_id",
        "received_at",
    ),
    # Only waiting events, so finding a clinic's next one stays fast as history grows.
    Index("ix_inbound_events_waiting", "clinic_id", "received_at",
          postgresql_where=text("processing_status IN ('queued', 'waiting', 'retrying', 'needs_attention', 'processing')")),
)


class SyncAlert(Base, Autoid):
    """One problem keeping a clinic's CRM events from OpenDental; open until it is gone.

    audience "clinic": the clinic manager is emailed and every team member notified in the
    app. audience "internal": a problem in our app, for our team (logs and tools.sync_line).
    Events with the same code and subject share one open alert, so a problem is announced
    once, not once per event or per retry.
    """
    __tablename__ = "sync_alerts"

    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    audience: Mapped[str] = mapped_column(String, nullable=False)
    code: Mapped[str] = mapped_column(String, nullable=False)
    subject_key: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    message: Mapped[str] = mapped_column(String, nullable=False)  # what to fix; never patient details
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    emailed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    email_error: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    __table_args__ = (
        Index("uq_sync_alerts_open", "clinic_id", "code", "subject_key", unique=True,
              postgresql_where=text("resolved_at IS NULL")),
    )


class UserNotification(Base, Autoid):
    """An in-app notification (the bell) for one person: a clinic's sync alert (alert_id), or a
    notice (kind, message) about a clinic (clinic_id), e.g. that its DSO switched it off, or about
    a DSO's own wallet (dso_id, no clinic), e.g. that it was topped up. A notice with dso_id was
    sent to the DSO's team, one without to the clinic's own (services.notification_service shows
    each only while its reader is on that team).

    subject_key (f4a100000028): what in the clinic a notice is about, for a notice that is taken
    out of the bell by itself once that thing is dealt with: a visit whose insurance needs fixing
    is named by the visit's id (services.eligibility.notices). Empty for every other notice."""
    __tablename__ = "user_notifications"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    alert_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sync_alerts.id", ondelete="CASCADE"), nullable=True)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="sync_alert", server_default="sync_alert")
    clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=True, index=True)
    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="CASCADE"), nullable=True, index=True)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    subject_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "alert_id", name="uq_user_notification_alert"),
        CheckConstraint("alert_id IS NOT NULL OR ((clinic_id IS NOT NULL OR dso_id IS NOT NULL) "
                        "AND message IS NOT NULL)", name="ck_user_notification_about"),
        Index("ix_user_notifications_user_created", "user_id", "created_at"),
        # Finding a subject's notices, to take them out once it is dealt with.
        Index("ix_user_notifications_subject", "clinic_id", "kind", "subject_key",
              postgresql_where=text("subject_key IS NOT NULL")),
    )


class AlertEmail(Base, Autoid):
    """One person's email about a clinic alert: an outbox row, saved with the alert and sent by
    the email job (services.alert_emails), never by the clinic's line. Each person's delivery is
    tried on its own, so one failure is retried without emailing the others twice."""
    __tablename__ = "alert_emails"

    alert_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sync_alerts.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # When it is next tried; None once it is sent, given up, or its alert is closed.
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("alert_id", "user_id", name="uq_alert_email_recipient"),
        Index("ix_alert_emails_due", "next_attempt_at", postgresql_where=text("next_attempt_at IS NOT NULL")),
    )



class PendingSignup(Base, Autoid):
    """A sign-up waiting for its email code (owner, 2026-12-08: no code, no account). It becomes
    a user only when the code is entered (services.signup); until then it is nobody. After a day
    it no longer counts, so the email is free again for whoever proves it is theirs (a Google
    sign-up does at once)."""
    __tablename__ = "pending_signups"

    email: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String, nullable=False)
    password: Mapped[str] = mapped_column(String, nullable=False)  # its bcrypt hash, as users.password
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class EmailCode(Base, Autoid):
    """The 6-digit code last emailed to an address for one purpose ("signup", "password_reset"),
    and how many went out this hour: one row per address and purpose (services.email_codes).
    Only a keyed hash of the code is kept, and only until it is used or dies."""
    __tablename__ = "email_codes"

    purpose: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str] = mapped_column(String, nullable=False)
    code_hash: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # None once used or dead
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    wrong_tries: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Emails sent in the hour that began at window_started_at, and when the last one went.
    sends: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    window_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (UniqueConstraint("purpose", "email", name="uq_email_code_purpose_email"),)


class OutboundEmail(Base, Autoid):
    """One email to one person about their account or team (a sign-up code, an invite, a new
    clinic): an outbox row, saved with what it is about and sent by the worker
    (services.account_emails), never by the API."""
    __tablename__ = "outbound_emails"

    to_email: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # which message (app.emails.messages)
    # What fills the message in, encrypted: it can hold a code or an invite link. Emptied once
    # the email is sent, replaced or dropped.
    data: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # A newer email to the same person with the same key replaces this one while it waits.
    replace_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # Not sent by then (a code that no longer works, an invite that ran out): dropped.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # When it is next tried; None once it is sent, replaced, dropped or given up.
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    __table_args__ = (
        Index("ix_outbound_emails_due", "next_attempt_at", postgresql_where=text("next_attempt_at IS NOT NULL")),
        Index("ix_outbound_emails_waiting", "to_email", "replace_key",
              postgresql_where=text("next_attempt_at IS NOT NULL")),
    )


class Audit_logs(Base, Autoid):
    """Who did what. Two kinds of row share the table.

    Rows of a clinic's or a DSO's own audit log (shown = true, written by
    services.audit_logs.record_event): the log of clinic_id, of dso_id, or of both. Each names
    who did it as they were then (actor_*) and says what happened in a sentence (summary).
    The other rows (shown = false: the journal's steps, internal wallet saves, and every row
    from before these logs existed) are for our team only.

    Rows are final: the app refuses to change or delete one (services.audit_logs), and so
    does the database (migration f4a100000006)."""
    __tablename__ = "audit_logs"
    clinic_id = Column(UUID(as_uuid=True), nullable=True)
    entity_type = Column(String, nullable=False)
    entity_id = Column(String, nullable=True)
    action = Column(String, nullable=False)
    status = Column(String, nullable=False)
    source = Column(String, nullable=False)
    details = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # Added by f4a100000006, in this order.
    dso_id = Column(UUID(as_uuid=True), nullable=True)
    shown = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    category = Column(String, nullable=True)
    summary = Column(Text, nullable=True)
    target = Column(String, nullable=True)
    actor_kind = Column(String, nullable=True)       # person | fumisync | support
    actor_user_id = Column(UUID(as_uuid=True), nullable=True)  # never sent to the frontend
    actor_name = Column(String, nullable=True)
    actor_email = Column(String, nullable=True)

    __table_args__ = (
        # Each log reads newest first, a page at a time.
        Index("ix_audit_logs_clinic_log", "clinic_id", "created_at", "id", postgresql_where=text("shown")),
        Index("ix_audit_logs_dso_log", "dso_id", "created_at", "id", postgresql_where=text("shown")),
    )


class AuditRowsAreFinal(Exception):
    """An audit row was about to be changed or deleted."""


@event.listens_for(Audit_logs, "before_update")
@event.listens_for(Audit_logs, "before_delete")
def _audit_rows_are_final(mapper, connection, row):
    session = object_session(row)
    if session is None or session.is_modified(row) or row in session.deleted:
        raise AuditRowsAreFinal("audit_logs rows are final: they cannot be changed or deleted")


class AgreementAcceptance(Base, Autoid):
    """Someone accepted one of FumiSync's agreements, in one version (app.domain.agreements):
    the proof, kept as it was then (migration f4a100000021, owner 2026-12-15).

    A person's own Terms of Service or Privacy Policy: dso_id and clinic_id are empty. A
    business's Business Associate Agreement: signed by one of its admins for a DSO (dso_id) or a
    standalone clinic (clinic_id), with the signer's job title. The signer's name and email, and
    the business's name, are copied as they were, so the proof reads the same after any rename.

    Ids are kept without foreign keys, as in audit_logs: the proof outlives a removed person.
    Rows are final: the app never changes or deletes one, and neither does the database."""
    __tablename__ = "agreement_acceptances"

    document: Mapped[str] = mapped_column(String(20), nullable=False)  # terms | privacy | baa
    version: Mapped[str] = mapped_column(String(20), nullable=False)
    user_id = Column(UUID(as_uuid=True), nullable=False)
    signer_name: Mapped[str] = mapped_column(String, nullable=False)
    signer_email: Mapped[str] = mapped_column(String, nullable=False)
    signer_title: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # BAA only
    dso_id = Column(UUID(as_uuid=True), nullable=True)
    clinic_id = Column(UUID(as_uuid=True), nullable=True)
    business_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # BAA only
    ip_address: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("document IN ('terms', 'privacy', 'baa')", name="ck_agreement_document"),
        CheckConstraint(
            "(document = 'baa' AND signer_title IS NOT NULL AND business_name IS NOT NULL "
            "AND ((dso_id IS NULL) <> (clinic_id IS NULL))) "
            "OR (document <> 'baa' AND dso_id IS NULL AND clinic_id IS NULL)",
            name="ck_agreement_business"),
        # A person accepts each version of their own documents once; a business signs each
        # version of its BAA once (whichever admin signs first).
        Index("uq_agreement_person", "user_id", "document", "version", unique=True,
              postgresql_where=text("document <> 'baa'")),
        Index("uq_agreement_dso_baa", "dso_id", "version", unique=True,
              postgresql_where=text("document = 'baa' AND dso_id IS NOT NULL")),
        Index("uq_agreement_clinic_baa", "clinic_id", "version", unique=True,
              postgresql_where=text("document = 'baa' AND clinic_id IS NOT NULL")),
    )


@event.listens_for(AgreementAcceptance, "before_update")
@event.listens_for(AgreementAcceptance, "before_delete")
def _agreement_rows_are_final(mapper, connection, row):
    session = object_session(row)
    if session is None or session.is_modified(row) or row in session.deleted:
        raise AuditRowsAreFinal("agreement_acceptances rows are final: they cannot be changed or deleted")


class RoleAssignment(Base, Autoid):
    __tablename__ = "role_assignments"

    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    scope_type: Mapped[ScopeType] = mapped_column(Enum(ScopeType, name="scope_type_enum"), nullable=False)
    role: Mapped[RoleType] = mapped_column(Enum(RoleType, name="role_type_enum"), nullable=False)
    dso_id = Column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="CASCADE"), nullable=True)
    clinic_id = Column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("uq_active_dso_membership", "user_id", "dso_id", unique=True,
              postgresql_where=text("scope_type = 'DSO' AND is_active")),
        Index("uq_active_clinic_membership", "user_id", "clinic_id", unique=True,
              postgresql_where=text("scope_type = 'CLINIC' AND is_active")),
        Index(
            "ix_role_assignments_user_scope_dso_active",
            "user_id",
            "scope_type",
            "dso_id",
            "is_active",
        ),
        Index(
            "ix_role_assignments_user_scope_clinic_active",
            "user_id",
            "scope_type",
            "clinic_id",
            "is_active",
        ),
    )


class MemberInvite(Base, Autoid):
    __tablename__ = "member_invites"

    email = Column(String, nullable=False)
    token_hash = Column(String, nullable=False, unique=True)
    scope_type: Mapped[ScopeType] = mapped_column(Enum(ScopeType, name="scope_type_enum"), nullable=False)
    role: Mapped[RoleType] = mapped_column(Enum(RoleType, name="role_type_enum"), nullable=False)
    dso_id = Column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="CASCADE"), nullable=True)
    clinic_id = Column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=True)
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # One pending invite per person and scope: a new invite revokes the earlier one, and the
    # database holds that when two are issued at once (f4a100000004).
    __table_args__ = (
        Index("uq_pending_dso_invite", "email", "dso_id", unique=True,
              postgresql_where=text("scope_type = 'DSO' AND accepted_at IS NULL AND revoked_at IS NULL")),
        Index("uq_pending_clinic_invite", "email", "clinic_id", unique=True,
              postgresql_where=text("scope_type = 'CLINIC' AND accepted_at IS NULL AND revoked_at IS NULL")),
    )



class AppointmentSyncLog(Base, Autoid):
    __tablename__ = "appointment_sync_logs"

    clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid= True), ForeignKey("registered_clinics.id", ondelete= "CASCADE"), nullable=False)
    pat_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid= True), ForeignKey("patients.id", ondelete= "CASCADE"), nullable=True)
    appointment_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid= True), ForeignKey("appointments.id", ondelete= "SET NULL"), nullable=True)
    inbound_event_id : Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid= True), ForeignKey("inbound_events.id", ondelete= "SET NULL"), nullable=True)
    direction: Mapped[SyncDirection] = mapped_column(Enum(SyncDirection, name= "sync_direction_enum"), nullable= False)
    appointment_status: Mapped[str] = mapped_column(String, nullable=False)
    sync_status: Mapped[SyncStatus] = mapped_column(Enum(SyncStatus, name="sync_status_enum"), nullable=False,default=SyncStatus.QUEUED, server_default=SyncStatus.QUEUED.name)
    change_key: Mapped[str] = mapped_column(String, nullable=False)
    event_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    contact_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    apt_num: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    patient_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    patient_name_search: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True,)
    reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer,nullable=False,default=0,server_default="0",)
    operation: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    payload: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    failure_source: Mapped[SyncFailureSource] = mapped_column(Enum(SyncFailureSource, name="sync_failure_source_enum"), nullable=False, default=SyncFailureSource.NONE,server_default=SyncFailureSource.NONE.name ,index=True)
    counts_toward_usage: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,server_default="false", index=True)
    is_billable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,server_default="false", index=True)
    billing_processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True),nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),nullable=False,server_default=func.now())
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True),nullable=True)
    # A write a dental system does later (PracticeWrite): "pending" until it says the write is
    # done, then "written". NULL for every other log (f4a100000022).
    write_state: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)

    __table_args__ = (
        UniqueConstraint("change_key", name="uq_appointment_sync_logs_change_key"),
     
        Index(
            "ix_sync_logs_clinic_started_id",
            "clinic_id",
            "started_at",
            "id"
        ),
        Index(
            "ix_sync_logs_clinic_status_started_at",
            "clinic_id",
            "sync_status",
            "started_at",
            "id"
        ),

        Index(
            "ix_sync_logs_started_id",
            "started_at",
            "id",
        )

    )



class Wallet(Base, Autoid):
    __tablename__ = "wallets"

    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete= "CASCADE"), nullable = True,  index= True)

    clinic_id: Mapped[Optional[uuid.UUID]] =  mapped_column(UUID(as_uuid= True), ForeignKey("registered_clinics.id", ondelete= "CASCADE"), nullable= True, index =True)

    parent_wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid= True), ForeignKey("wallets.id", ondelete= "SET NULL"), nullable= True, index = True)

    wallet_type: Mapped[WalletType] = mapped_column(Enum(WalletType, name="wallet_type_enum"), nullable= False, index= True)

    status: Mapped[WalletStatus] =mapped_column(Enum(WalletStatus, name= "wallet_status_enum"), nullable = False , default= WalletStatus.ACTIVE, server_default= WalletStatus.ACTIVE.name, index= True)

    # A balance in FumiSync's ledger, not a ToroForge wallet (owner, 2026-12-10): no password, no
    # KYC. Its address (FSW-XXXX-XXXX-XXXX, domain.wallet_address) is FumiSync's own and unique
    # (uq_wallet_address): a transfer goes to it. Its name need not be unique.
    name: Mapped[str] = mapped_column(String, nullable=False)

    address: Mapped[str] = mapped_column(String(18), nullable=False, default=new_address)

    currency: Mapped[str] = mapped_column(String, nullable=False, default= "USD", server_default="USD")

    cached_balance_minor: Mapped[int] = mapped_column(BigInteger, nullable= False, default= 0, server_default= "0")

    auto_debit_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default= False, server_default= "false", index= True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone= True), nullable= False, server_default=func.now())

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone= True), nullable= False, server_default=func.now(), onupdate=func.now())


    __table_args__ = (
        Index("uq_wallet_dso_treasury", "dso_id", unique=True,
              postgresql_where=text("wallet_type = 'DSO_TREASURY'")),
        UniqueConstraint("clinic_id", "wallet_type", name= "uq_wallet_clinic_type"),
        Index("uq_wallet_address", "address", unique=True),
        Index("ix_walletss_dso_clinic_parent", "dso_id", "clinic_id", "parent_wallet_id")
    )


class ExternalOperation(Base, Autoid):
    """Durable encrypted intent/result; remote success precedes local application."""
    __tablename__ = "external_operations"
    operation_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    resource_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    request_hash: Mapped[str] = mapped_column(String, nullable=False)
    # What was asked of the provider, kept until the result is applied so an automatic
    # check can look the action up again (e.g. search OpenDental for the appointment).
    request_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    state: Mapped[str] = mapped_column(String, nullable=False, default="in_flight")
    secrets_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    result_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    failure_code: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    # Stuck (its outcome unknown): when the automatic check last asked the provider about it, and
    # when it asks again (reconciliation_service.ASK_AGAIN_AFTER). Empty: never asked, first.
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    next_check_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        Index("uq_external_operation_active_resource", "resource_id", "action", unique=True,
              postgresql_where=text("state IN ('in_flight', 'uncertain', 'succeeded')")),
    )


class BillingSubscription(Base, Autoid):
    __tablename__ = "billing_subscriptions"

    scope_type: Mapped[ScopeType] = mapped_column(Enum(ScopeType, name="scope_type_enum"), nullable= False, index =True)

    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete= "CASCADE"), nullable= True, index = True)

    clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid= True), ForeignKey("registered_clinics.id", ondelete= "CASCADE"), nullable= True, index= True )

    wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid = True), ForeignKey("wallets.id", ondelete= "SET NULL"), nullable= True, index= True)

    status: Mapped[SubscriptionStatus] = mapped_column(Enum(SubscriptionStatus, name= "subscription_status_enum"), nullable=False, default=SubscriptionStatus.TRAILING, server_default= SubscriptionStatus.TRAILING.name, index= True)

    billing_cycle: Mapped[BillingCycle] = mapped_column(Enum(BillingCycle, name= "Billing_cycle_enum"), nullable= False, default= BillingCycle.MONTHLY, server_default = BillingCycle.MONTHLY.name)

    payment_provider:  Mapped[PaymentProvider] = mapped_column(Enum(PaymentProvider, name= "payment_provider_enum"), nullable=False, default=PaymentProvider.STRIPE, server_default=PaymentProvider.STRIPE.name, index= True)

    plan_code: Mapped[BillingPlanCode] = mapped_column(Enum(BillingPlanCode,name="billing_plan_code_enum"),
    nullable=False, index=True)

    base_price_minor: Mapped[int] = mapped_column(BigInteger, nullable= False)

    currency: Mapped[str] = mapped_column(String, nullable=False, default="USD", server_default="USD")

    included_sync_threshold: Mapped[int] = mapped_column(Integer, nullable=False)

    external_subscription_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)

    current_period_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    current_period_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    next_billing_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    canceled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_billing_subscriptions_scope_status", "scope_type", "status"),
        Index("ix_billing_subscriptions_dso_status", "dso_id", "status"),
        Index("ix_billing_subscriptions_clinic_status", "clinic_id", "status"),
    )




class UsageEvent(Base, Autoid):
    __tablename__ = "usage_events"

    wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("wallets.id", ondelete="SET NULL"), nullable=True,index=True)

    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="SET NULL"), nullable=True, index=True)

    clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="SET NULL"),  nullable=True, index=True)

    feature_code: Mapped[UsageFeatureCode] = mapped_column(Enum(UsageFeatureCode, name="usage_feature_code_enum"), nullable=False, index=True,
    )

    quantity: Mapped[int] = mapped_column(Integer, nullable=False)

    unit_price_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    total_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    currency: Mapped[str] = mapped_column(String, nullable=False, default="USD", server_default="USD")

    billing_status: Mapped[UsageBillingStatus] = mapped_column(Enum(UsageBillingStatus, name="usage_billing_status_enum"), nullable=False, default=UsageBillingStatus.PENDING,server_default=UsageBillingStatus.PENDING.name, index=True)

    charge_provider: Mapped[Optional[PaymentProvider]] = mapped_column(Enum(PaymentProvider, name="usage_charge_provider_enum"), nullable=True, index=True)

    reference_type: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    reference_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_usage_events_clinic_feature_created", "clinic_id", "feature_code", "created_at"),
        Index("ix_usage_events_dso_feature_created", "dso_id", "feature_code", "created_at"),
    )




class DailySyncUsageSummary(Base, Autoid):
    __tablename__ = "daily_sync_usage_summaries"

    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="SET NULL"), nullable=True,index=True)

    clinic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False, index=True)

    usage_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    total_sync_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    successful_syncs: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    customer_configuration_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    open_dental_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    crm_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    webhook_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    internal_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    unknown_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    counted_usage_units: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    included_units_applied: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    billable_overage_units: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    aggregation_status: Mapped[DailySyncAggregationStatus] = mapped_column(Enum(DailySyncAggregationStatus, name="daily_sync_aggregation_status_enum"), nullable=False,default=DailySyncAggregationStatus.PENDING, server_default=DailySyncAggregationStatus.PENDING.name,index=True,)

    usage_event_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("usage_events.id", ondelete="SET NULL"), nullable=True,index=True)

    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,server_default=func.now())

    __table_args__ = (
        UniqueConstraint("clinic_id", "usage_date", name="uq_daily_sync_usage_clinic_date"),
    )
    



class WalletLedgerEntry(Base, Autoid):
    __tablename__ = "wallet_ledger_entries"

    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False, index=True)

    counterparty_wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True),ForeignKey("wallets.id", ondelete="SET NULL"), nullable=True,index=True)

    transaction_group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False,default=uuid.uuid4, index=True)

    entry_type: Mapped[LedgerEntryType] = mapped_column(Enum(LedgerEntryType, name="ledger_entry_type_enum"), nullable=False, index=True)

    direction: Mapped[LedgerDirection] = mapped_column(Enum(LedgerDirection, name="ledger_direction_enum"), nullable=False,index=True)

    status: Mapped[LedgerStatus] = mapped_column(Enum(LedgerStatus, name="ledger_status_enum"),nullable=False, default=LedgerStatus.PENDING, server_default=LedgerStatus.PENDING.name, index=True)

    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    currency: Mapped[str] = mapped_column(String, nullable=False, default="USD", server_default="USD")

    balance_after_minor: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    provider: Mapped[PaymentProvider] = mapped_column(Enum(PaymentProvider, name="ledger_payment_provider_enum"), nullable=False, default=PaymentProvider.INTERNAL,server_default=PaymentProvider.INTERNAL.name, index=True)

    external_transaction_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)

    reference_type: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    reference_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True, index=True)

    details: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)

    posted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    failure_reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_wallet_ledger_wallet_created", "wallet_id", "created_at"),
        Index("ix_wallet_ledger_reference", "reference_type", "reference_id"),
    )



class WalletTransfer(Base, Autoid):
    __tablename__ = "wallet_transfers"

    from_wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False,index=True)

    to_wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False, index=True)

    initiated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    currency: Mapped[str] = mapped_column(String, nullable=False, default="USD", server_default="USD")

    status: Mapped[WalletTransferStatus] = mapped_column(Enum(WalletTransferStatus, name="wallet_transfer_status_enum"), nullable=False, default=WalletTransferStatus.PENDING, server_default=WalletTransferStatus.PENDING.name, index=True)

    # A move in FumiSync's ledger (owner, 2026-12-10; billing.wallet_transfer_service): completed
    # when it is saved. Older rows may be pending or failed, from when it went through ToroForge.
    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True, index=True)

    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())




class PaymentTransaction(Base, Autoid):
    __tablename__ = "payment_transactions"

    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("Dsos.id", ondelete="SET NULL"), nullable=True,index=True)

    clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="SET NULL"), nullable=True, index=True)

    wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("wallets.id", ondelete="SET NULL"), nullable=True, index=True)

    subscription_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("billing_subscriptions.id", ondelete="SET NULL"), nullable=True, index=True,)

    provider: Mapped[PaymentProvider] = mapped_column(Enum(PaymentProvider, name="payment_transaction_provider_enum"), nullable=False, index=True)

    purpose: Mapped[str] = mapped_column(String, nullable=False, index=True)

    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    # FumiSync's fee, paid by the customer on top of amount_minor (owner, 2026-12-09;
    # services.billing.funding_fees). 0 for a top-up with no fee, and for every one before.
    fee_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")

    # Who started it: they get its receipt by email (services.billing.funding_receipts). None for
    # top-ups started before receipts (f4a100000017), and once that person's account is deleted.
    started_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # ToroForge's processing fee, as its payment record reports it (TX_Fee), paid by the customer on
    # its payment page. The receipt adds it to show the total paid. None when ToroForge reported none.
    provider_fee_minor: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    currency: Mapped[str] = mapped_column(String, nullable=False, default="USD", server_default="USD")

    external_payment_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, unique=True, index=True)

    status: Mapped[PaymentTransactionStatus] = mapped_column(Enum(PaymentTransactionStatus, name="payment_transaction_status_enum"), nullable=False, default=PaymentTransactionStatus.PENDING,server_default=PaymentTransactionStatus.PENDING.name, index=True,
    )

    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True, index=True)

    failure_reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    details: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)

    succeeded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    failed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # When FumiSync last asked ToroForge about it (a top-up being paid, one watched for a late
    # payment, a funding start whose answer was lost), and when it asks again (a funding start's
    # schedule, reconciliation_service.ASK_AGAIN_AFTER). Empty: never asked, first (f4a100000025).
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    next_check_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_payment_transactions_dso_created", "dso_id", "created_at"),
        Index("ix_payment_transactions_clinic_created", "clinic_id", "created_at"),
        Index("ix_payment_transactions_wallet_created", "wallet_id", "created_at"),
    )
