from datetime import datetime, timezone
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from dataclasses import dataclass
from typing import Any, Optional
from app.security.encryption import encrypt_json_secret, encrypt_secret, hash_lookup
from app.models.entities import AppointmentSyncLog, SyncDirection, SyncStatus, SyncFailureSource
from app.services.sync_log_events import publish_sync_log_changed
import uuid
import json
from sqlalchemy.exc import IntegrityError
from app.security.search_index import name_index

# A sync log stands for one change at one point in an appointment's history; resends of that
# change (identical webhooks) share it. The same payload after a different change (Scheduled,
# then Cancelled, then Scheduled again) is a new change and gets its own log, keyed
# "<change key>|<id of the log it follows>", so the unique change key still stops two racing
# copies, and the change key itself is the part before "|".
FOLLOWS = "|"


def holds_success(sync_log: AppointmentSyncLog) -> bool:
    """The change went through. That is final: later deliveries of the same change (a resend
    still retrying, an older copy closed as superseded) never overwrite it, so the log stays
    counted and billed once. Superseded is not a success: a later delivery may still apply it."""
    return sync_log.sync_status == SyncStatus.PROCESSED and sync_log.operation != "superseded"


@dataclass
class SyncLogInput:
    clinic_id : uuid.UUID
    inbound_event_id: Optional[uuid.UUID]
    pat_id: Optional[uuid.UUID]
    appointment_id: Optional[uuid.UUID]
    contact_id : str
    event_id: Optional[str]
    apt_num: Optional[int]
    patient_name: Optional[str]
    date_str: str
    start_str: str
    end_str: str
    appointment_status: str
    direction: SyncDirection
    payload: Optional[dict[str, Any]]


class AppointmentSyncLogService:
    def __init__(self, db: AsyncSession):
        self.db = db

    def build_change_key(self, data:SyncLogInput)-> str:
        raw_key = json.dumps([str(data.clinic_id), data.event_id, data.contact_id,
            data.date_str, data.start_str, data.end_str, data.appointment_status,
            data.direction.value, data.payload], sort_keys=True, default=str)
        return hash_lookup(raw_key)

    async def mark_write_pending(self, sync_log: AppointmentSyncLog, *, reason: str | None = None) -> AppointmentSyncLog:
        """Accepted by a dental system that writes it later (practice_writes): Pending until the
        system says it wrote it. The log keeps its success; only how it reads changes."""
        sync_log.write_state = "pending"
        if reason is not None:
            sync_log.reason = reason
        await self.db.commit()
        await self.publish_change(sync_log)
        return sync_log

    async def mark_written(self, sync_log: AppointmentSyncLog, *, reason: str) -> AppointmentSyncLog:
        sync_log.write_state = "written"
        sync_log.reason = reason
        await self.db.commit()
        await self.publish_change(sync_log)
        return sync_log

    async def mark_not_written(self, sync_log: AppointmentSyncLog, *, reason: str) -> AppointmentSyncLog:
        """The dental system said it did not write what it had accepted. A failure, though the log
        recorded a success when it was accepted: so not through mark_failure, which keeps one."""
        sync_log.sync_status = SyncStatus.FAILED
        sync_log.write_state = None
        sync_log.reason = reason
        sync_log.failure_source = SyncFailureSource.OPEN_DENTAL  # the dental system's side
        sync_log.counts_toward_usage = False
        sync_log.is_billable = False
        sync_log.completed_at = datetime.now(timezone.utc)
        await self.db.commit()
        await self.publish_change(sync_log)
        return sync_log

    async def mark_write_superseded(self, sync_log: AppointmentSyncLog, *, reason: str) -> AppointmentSyncLog:
        """A change the dental system did not write, not sent again: a newer change of the appointment
        stands (practice_writes). Pending no more, and done, as mark_superseded; not through it,
        which keeps the success recorded when it was accepted, and so the Pending."""
        sync_log.sync_status = SyncStatus.PROCESSED
        sync_log.write_state = None
        sync_log.operation = "superseded"
        sync_log.reason = reason
        sync_log.failure_source = SyncFailureSource.NONE
        sync_log.counts_toward_usage = False
        sync_log.is_billable = False
        sync_log.completed_at = datetime.now(timezone.utc)
        await self.db.commit()
        await self.publish_change(sync_log)
        return sync_log

    async def publish_change(self, sync_log: AppointmentSyncLog) -> None:
        clinic_id = sync_log.clinic_id
        if clinic_id is None:
            return

        await publish_sync_log_changed(
            self.db,
            clinic_id=clinic_id,
            sync_log_id=sync_log.id,
        )
    
    def normalize_search_text(self, value: str | None) -> str | None:
        if not value:
            return None
        
        normalized= " ".join(value.lower().strip().split())
        return normalized or None 
    
    async def find_sync_log(self, data: SyncLogInput) -> AppointmentSyncLog | None:
        """The sync log this change shares, or None: the appointment's latest log, when that
        log is the same change (this is a resend). See FOLLOWS."""
        change_key = self.build_change_key(data)
        if not await self._key_taken(change_key):
            return None  # the usual case: a change never seen before, one indexed lookup
        latest = await self._latest_log(data)
        if latest is not None and latest.change_key.split(FOLLOWS, 1)[0] == change_key:
            return latest
        return None

    async def free_change_key(self, data: SyncLogInput) -> str:
        """The key for a new log of this change: its change key, or, when an earlier log of the
        same change exists, "<change key>|<id of the appointment's latest log>"."""
        change_key = self.build_change_key(data)
        if not await self._key_taken(change_key):
            return change_key
        latest = await self._latest_log(data)
        return f"{change_key}{FOLLOWS}{latest.id}" if latest is not None else change_key

    async def _key_taken(self, change_key: str) -> bool:
        return bool(await self.db.scalar(select(exists().where(AppointmentSyncLog.change_key == change_key))))

    async def _latest_log(self, data: SyncLogInput) -> AppointmentSyncLog | None:
        # Only asked when this change was seen before (a resend, or the same change again). A
        # dental-system change may not have a CRM appointment yet: its appointment is its AptNum.
        same_appointment = (AppointmentSyncLog.apt_num == data.apt_num if data.direction == SyncDirection.OD_TO_CRM
                            else AppointmentSyncLog.event_id == data.event_id)
        return await self.db.scalar(
            select(AppointmentSyncLog)
            .where(AppointmentSyncLog.clinic_id == data.clinic_id, same_appointment,
                   AppointmentSyncLog.direction == data.direction)
            .order_by(AppointmentSyncLog.started_at.desc(), AppointmentSyncLog.id.desc()).limit(1))

    def build_sync_log(self, data: SyncLogInput, *, change_key: str | None = None) -> AppointmentSyncLog:
        """A new sync log, not yet added or committed (the caller decides the transaction).
        change_key: from free_change_key; defaults to the change's own key.

        A log tied to an inbound event keeps no copy of the payload: the event holds the one
        copy, and the detail view reads it from there. Patient data is then stored once."""
        return AppointmentSyncLog(
            id=uuid.uuid4(),
            clinic_id = data.clinic_id,
            inbound_event_id = data.inbound_event_id,
            pat_id = data.pat_id,
            appointment_id= data.appointment_id,
            contact_id=encrypt_secret(data.contact_id),
            event_id=data.event_id,
            apt_num=data.apt_num,
            patient_name=encrypt_secret(data.patient_name) if data.patient_name else None,
            patient_name_search=name_index(data.patient_name),
            direction=data.direction,
            appointment_status=data.appointment_status,
            sync_status=SyncStatus.QUEUED,
            change_key=change_key or self.build_change_key(data),
            attempt_count=0,
            payload=None if data.inbound_event_id else encrypt_json_secret(data.payload),
            reason=None,
            completed_at=None,
        )

    async def get_or_create_sync_log(self, data: SyncLogInput) -> AppointmentSyncLog:
        sync_log = await self.find_sync_log(data)

        if not sync_log:
            sync_log = self.build_sync_log(data, change_key=await self.free_change_key(data))
            self.db.add(sync_log)
            try:
                await self.db.commit()
            except IntegrityError:
                await self.db.rollback()
                existing = await self.find_sync_log(data)
                if existing is None:
                    raise
                return existing
            await self.db.refresh(sync_log)
            await self.publish_change(sync_log)
        return sync_log
        

    async def _keeps_success(self, sync_log: AppointmentSyncLog) -> bool:
        """True, with the log left as it is, when it already records a success (holds_success).
        The session is still committed, as every writer does: callers rely on it to save
        their own changes (the event's new status, a booking's progress)."""
        if not holds_success(sync_log):
            return False
        await self.db.commit()
        return True

    async def mark_processing(self, sync_log: AppointmentSyncLog) -> AppointmentSyncLog:
        if await self._keeps_success(sync_log):
            return sync_log
        sync_log.sync_status = SyncStatus.PROCESSING
        sync_log.reason = None
        sync_log.completed_at = None
        sync_log.attempt_count += 1

        await self.db.commit()
        await self.db.refresh(sync_log)
        await self.publish_change(sync_log)
        return sync_log
    
    
    
    async def mark_waiting(self, sync_log: AppointmentSyncLog, *, reason: str, failure_source: SyncFailureSource) -> AppointmentSyncLog:
        """Still on its way: shown as in progress, never billed, nothing counted as failed."""
        if await self._keeps_success(sync_log):
            return sync_log
        sync_log.sync_status = SyncStatus.QUEUED
        sync_log.reason = reason
        sync_log.failure_source = failure_source
        sync_log.counts_toward_usage = False
        sync_log.is_billable = False
        sync_log.completed_at = None
        await self.db.commit()
        await self.db.refresh(sync_log)
        await self.publish_change(sync_log)
        return sync_log

    async def mark_superseded(self, sync_log: AppointmentSyncLog, *, reason: str) -> AppointmentSyncLog:
        """Done without calling OpenDental: a newer change to the appointment already went through."""
        if await self._keeps_success(sync_log):
            return sync_log  # another delivery of this change went through: that stands
        sync_log.sync_status = SyncStatus.PROCESSED
        sync_log.operation = "superseded"
        sync_log.reason = reason
        sync_log.failure_source = SyncFailureSource.NONE
        sync_log.counts_toward_usage = False
        sync_log.is_billable = False
        sync_log.completed_at = datetime.now(timezone.utc)
        await self.db.commit()
        await self.db.refresh(sync_log)
        await self.publish_change(sync_log)
        return sync_log

    async def mark_operation(self, sync_log: AppointmentSyncLog, *, operation: str) -> AppointmentSyncLog:
        if await self._keeps_success(sync_log):
            return sync_log
        sync_log.operation = operation
        await self.db.commit()
        await self.db.refresh(sync_log)
        await self.publish_change(sync_log)
        return sync_log
    


    async def mark_success(self, sync_log: AppointmentSyncLog, *, reason: str ="Sync completed successfully", appointment_id : Optional[uuid.UUID]= None,  operation: str, pat_id: Optional[uuid.UUID]= None, apt_num: Optional[int]= None, billable: bool = True) -> AppointmentSyncLog:
        if await self._keeps_success(sync_log):
            return sync_log  # the first success is the one counted (a resend finds nothing to change)
        sync_log.sync_status = SyncStatus.PROCESSED
        sync_log.reason = reason
        sync_log.operation = operation
        sync_log.completed_at = datetime.now(timezone.utc)
        sync_log.appointment_id = appointment_id or sync_log.appointment_id
        sync_log.pat_id = pat_id or sync_log.pat_id
        sync_log.apt_num = apt_num or sync_log.apt_num
        sync_log.failure_source = SyncFailureSource.NONE
        sync_log.counts_toward_usage = billable
        sync_log.is_billable = billable
        
        await self.db.commit()
        await self.db.refresh(sync_log)
        await self.publish_change(sync_log)
        return sync_log 
    



    
    async def mark_failure(self, sync_log: AppointmentSyncLog, *, reason: str, should_retry: bool, operation: str | None, failure_source: SyncFailureSource, billable: bool | None = None) -> AppointmentSyncLog:
        if await self._keeps_success(sync_log):
            return sync_log  # the failing delivery keeps its own status and alerts on its event
        sync_log.sync_status = (
            SyncStatus.RETRYING if should_retry else SyncStatus.FAILED
        )
        sync_log.reason = reason
        sync_log.failure_source = failure_source

        if failure_source == SyncFailureSource.CUSTOMER_CONFIGURATION:
            sync_log.counts_toward_usage = True
            sync_log.is_billable = True
        else:
            sync_log.counts_toward_usage = False
            sync_log.is_billable = False

        if billable is not None:
            sync_log.counts_toward_usage = billable
            sync_log.is_billable = billable

        if operation is not None: 
            sync_log.operation = operation 
        if not should_retry:
            sync_log.completed_at = datetime.now(timezone.utc)

        await self.db.commit()
        await self.db.refresh(sync_log)
        await self.publish_change(sync_log)
        return sync_log

