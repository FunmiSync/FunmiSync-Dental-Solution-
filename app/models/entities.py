from sqlalchemy import Column, String, Integer, DateTime, Text, func, ForeignKey, UniqueConstraint, Date, BigInteger, Boolean, Enum, text
from sqlalchemy import event
from sqlalchemy.orm import relationship, Mapped, mapped_column, object_session
from datetime import datetime, date
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy import Index
from sqlalchemy.dialects.postgresql import JSON, UUID
from typing import Any, Optional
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



class WalletCreationRequestStatus(str, enum.Enum):
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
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
    username = Column(String, nullable=False)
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


class ClinicIntegrations(Base, Autoid):
    """One of a clinic's connections: its dental system (kind "practice") or its CRM ("crm").

    One row per kind, so another CRM or dental system is a new provider name and new
    credential names, not new columns. credentials holds the provider's private values by
    name, each encrypted on its own (services.clinic_connections lists the names). Saved keys
    are never sent back: the settings page shows only who changed them and when.

    The webhook secret is the CRM's: its workflow sends it with every webhook. After a
    rotation the previous one keeps working until previous_secret_until, or until the CRM
    first sends the new one (services.clinic_settings).
    """
    __tablename__ = "clinic_integrations"
    clinic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    credentials: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
    account_ref: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # GoHighLevel's location id
    webhook_secret: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    previous_webhook_secret: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    previous_secret_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    keys_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    keys_changed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    secret_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    secret_changed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    clinic = relationship("RegisteredClinics", back_populates="integrations")

    __table_args__ = (
        UniqueConstraint("clinic_id", "kind", name="uq_clinic_integration_kind"),
    )



class Patients(Base, Autoid):
    __tablename__ = "patients"
    FName = Column(String, nullable=True)
    LName = Column(String, nullable=True)
    Gender = Column(String, nullable=False)
    phone = Column(String, nullable=False)
    email = Column(String, nullable=True)
    pat_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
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
    AptNum: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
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
    clinic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    pat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("patients.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    clinic = relationship("RegisteredClinics", back_populates="appointments")
    patient = relationship("Patients", back_populates="appointments")

    __table_args__ = (
        UniqueConstraint("clinic_id", "AptNum", name="uq_clinic_AptNum"),
        UniqueConstraint("clinic_id", "event_id", name="uq_clinic_eventid"),
    )


class InboundEvent(Base, Autoid):
    __tablename__ = "inbound_events"

    clinic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),ForeignKey("registered_clinics.id", ondelete="CASCADE"), nullable=False)
    crm_type: Mapped[str] = mapped_column(String, nullable=False)
    event_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    contact_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    job_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Each clinic's waiting events form a line, worked through oldest first
    # (app/services/clinic_line.py). Waiting: queued, waiting, retrying, needs_attention and
    # processing (only left behind by a worker that died). Done: processed, superseded.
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
    """An in-app notification of a sync alert for one team member."""
    __tablename__ = "user_notifications"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    alert_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sync_alerts.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "alert_id", name="uq_user_notification_alert"),
        Index("ix_user_notifications_user_created", "user_id", "created_at"),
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
    apt_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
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

    status: Mapped[WalletStatus] =mapped_column(Enum(WalletStatus, name= "wallet_status_enum"), nullable = False , default= WalletStatus.PENDING, server_default= WalletStatus.PENDING.name, index= True)

    
    external_wallet_username: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    
    external_wallet_password_encrypted: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    external_wallet_address: Mapped[Optional[str]] = mapped_column(String, nullable= True, index= True) 

    currency: Mapped[str] = mapped_column(String, nullable=False, default= "USD", server_default="USD")

    cached_balance_minor: Mapped[int] = mapped_column(BigInteger, nullable= False, default= 0, server_default= "0")

    auto_debit_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default= False, server_default= "false", index= True)

    last_balance_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable= True)

    kyc_verified: Mapped[bool] = mapped_column(Boolean, nullable= False, index= True, server_default="false")

    failure_reason: Mapped[Optional[str]] = mapped_column(String, nullable= True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone= True), nullable= False, server_default=func.now())

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone= True), nullable= False, server_default=func.now(), onupdate=func.now())


    __table_args__ = (
        Index("uq_wallet_dso_treasury", "dso_id", unique=True,
              postgresql_where=text("wallet_type = 'DSO_TREASURY'")),
        UniqueConstraint("clinic_id", "wallet_type", name= "uq_wallet_clinic_type"),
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
    __table_args__ = (
        Index("uq_external_operation_active_resource", "resource_id", "action", unique=True,
              postgresql_where=text("state IN ('in_flight', 'uncertain', 'succeeded')")),
    )


class WalletCreationRequest(Base, Autoid):
    __tablename__ = "wallet_creation_requests"

    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True, index=True)

    scope_type: Mapped[ScopeType] = mapped_column(
        Enum(ScopeType, name="wallet_creation_scope_type_enum"),
        nullable=False,
        index=True,
    )

    clinic_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("registered_clinics.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    dso_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("Dsos.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("wallets.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    wallet_type: Mapped[WalletType] = mapped_column(
        Enum(WalletType, name="wallet_creation_wallet_type_enum"),
        nullable=False,
        index=True,
    )

    username: Mapped[str] = mapped_column(String, nullable=False)

    initiated_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    status: Mapped[WalletCreationRequestStatus] = mapped_column(
        Enum(WalletCreationRequestStatus, name="wallet_creation_request_status_enum"),
        nullable=False,
        default=WalletCreationRequestStatus.IN_PROGRESS,
        server_default=WalletCreationRequestStatus.IN_PROGRESS.name,
        index=True,
    )

    failure_reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        Index("ix_wallet_creation_requests_scope_status", "scope_type", "status"),
        Index("ix_wallet_creation_requests_clinic_status", "clinic_id", "status"),
        Index("ix_wallet_creation_requests_dso_status", "dso_id", "status"),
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

    external_transaction_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)

    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True, index=True)

    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    failure_reason: Mapped[Optional[str]] = mapped_column(String, nullable=True)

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

    __table_args__ = (
        Index("ix_payment_transactions_dso_created", "dso_id", "created_at"),
        Index("ix_payment_transactions_clinic_created", "clinic_id", "created_at"),
        Index("ix_payment_transactions_wallet_created", "wallet_id", "created_at"),
    )
