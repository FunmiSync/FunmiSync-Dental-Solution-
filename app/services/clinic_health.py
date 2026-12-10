import inspect
from datetime import datetime, timedelta, timezone

from app.domain.errors import RequestRefused
from app.models.entities import RegisteredClinics

OPENDENTAL_UNREACHABLE = "unreachable"
KEYS_REJECTED = "auth_failed"
# When the clinic's keys are rejected: check again this often, this many times, then wait
# for new keys (resume_after_new_keys). Retrying sooner cannot help: only new keys can.
KEY_CHECK_EVERY = timedelta(minutes=10)
KEY_CHECKS = 5
# A short outage is not worth anyone's attention; after this long the clinic list shows it.
UNREACHABLE_ATTENTION_AFTER = timedelta(hours=1)


def now()-> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    # SQLite (tests) gives back naive datetimes; PostgreSQL gives aware ones.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

def mark_webhook_auth_failed(clinic: RegisteredClinics)-> None:
    clinic.last_webhook_auth_failed_at = now()
    clinic.webhook_auth_failure_count = int(clinic.webhook_auth_failure_count or 0) + 1

def reset_webhook_failure_after_success(clinic:RegisteredClinics):
    clinic.webhook_auth_failure_count = 0
    clinic.last_webhook_auth_failed_at = None

def mark_od_auth_failed(clinic: RegisteredClinics, *, reason: str)-> None:
    clinic.od_health_status ="auth_failed"
    clinic.od_health_reason = reason
    clinic.od_health_changed_at = now()

def mark_od_health_ok(clinic:RegisteredClinics)-> None:
    clinic.od_health_status = "ok"
    clinic.od_health_reason = None
    clinic.od_health_changed_at = now()
    clinic.sync_paused_until = None  # OpenDental answered: the clinic's line can move again
    clinic.practice_key_checks = 0


def mark_keys_rejected(clinic: RegisteredClinics, *, reason: str, at: datetime | None = None) -> datetime | None:
    """The dental system rejected the clinic's keys: pause the clinic's line.

    The first rejection starts the count; each later one is a failed check. Returns when to
    check again (KEY_CHECK_EVERY later), or None after KEY_CHECKS failed checks: from then
    on the line waits for new keys and nothing wakes it until resume_after_new_keys."""
    at = at or now()
    if clinic.od_health_status != KEYS_REJECTED:
        clinic.od_health_status = KEYS_REJECTED
        clinic.od_health_changed_at = at  # since when the keys have been rejected
        clinic.practice_key_checks = 0
    else:
        clinic.practice_key_checks = (clinic.practice_key_checks or 0) + 1
    clinic.od_health_reason = reason
    if clinic.practice_key_checks >= KEY_CHECKS:
        clinic.sync_paused_until = None
        return None
    clinic.sync_paused_until = at + KEY_CHECK_EVERY
    return clinic.sync_paused_until


def waiting_for_new_keys(clinic: RegisteredClinics) -> bool:
    """Every check failed: only new keys can move the clinic's line now."""
    return clinic.od_health_status == KEYS_REJECTED and (clinic.practice_key_checks or 0) >= KEY_CHECKS


def clear_keys_rejected(clinic: RegisteredClinics) -> None:
    """New keys were saved: not known to work yet, but worth trying straight away."""
    if clinic.od_health_status == KEYS_REJECTED:
        clinic.od_health_status = None
        clinic.od_health_reason = None
        clinic.od_health_changed_at = now()
    clinic.practice_key_checks = 0
    clinic.sync_paused_until = None


def record_practice_answered(clinic: RegisteredClinics) -> bool:
    """The dental system answered: it is reachable and accepts the clinic's keys, so any
    pause ends. Changes nothing when that was already so; returns whether anything changed."""
    if clinic.od_health_status == "ok" and clinic.sync_paused_until is None:
        return False
    mark_od_health_ok(clinic)
    return True


class AnswerTracker:
    """Wraps a PracticeSystem and notes whether the system answered during one event.

    A result or a refusal both prove it is reachable and takes the clinic's keys; a
    timeout or rejected keys do not. The worker reads `answered` to record clinic health
    once, as its own step, instead of every call writing it."""

    def __init__(self, practice):
        self._practice = practice
        self.answered = False

    def __getattr__(self, name):
        attribute = getattr(self._practice, name)
        if not inspect.iscoroutinefunction(attribute):
            return attribute

        async def call(*args, **kwargs):
            try:
                result = await attribute(*args, **kwargs)
            except RequestRefused:
                self.answered = True
                raise
            self.answered = True
            return result
        return call


def mark_od_unreachable(clinic: RegisteredClinics, *, reason: str, at: datetime | None = None) -> datetime:
    """Pause the clinic's line of CRM events; returns when OpenDental is tried again.

    od_health_changed_at keeps the time OpenDental first stopped answering, so the wait
    grows with the outage: every 2 minutes at first, then 5, then 15.
    """
    at = at or now()
    if clinic.od_health_status != OPENDENTAL_UNREACHABLE or clinic.od_health_changed_at is None:
        clinic.od_health_status = OPENDENTAL_UNREACHABLE
        clinic.od_health_changed_at = at
    clinic.od_health_reason = reason
    down_for = at - as_utc(clinic.od_health_changed_at)
    if down_for < timedelta(minutes=10):
        wait = timedelta(minutes=2)
    elif down_for < timedelta(hours=1):
        wait = timedelta(minutes=5)
    else:
        wait = timedelta(minutes=15)
    clinic.sync_paused_until = at + wait
    return clinic.sync_paused_until


def opendental_paused_until(clinic: RegisteredClinics, at: datetime) -> datetime | None:
    """When the clinic's paused line tries OpenDental again, or None if it is not paused."""
    if clinic.sync_paused_until is None or as_utc(clinic.sync_paused_until) <= at:
        return None
    return as_utc(clinic.sync_paused_until)


def unreachable_too_long(clinic: RegisteredClinics, at: datetime) -> bool:
    return (clinic.od_health_status == OPENDENTAL_UNREACHABLE and clinic.od_health_changed_at is not None
            and at - as_utc(clinic.od_health_changed_at) >= UNREACHABLE_ATTENTION_AFTER)

def mark_crm_auth_failed(clinic: RegisteredClinics, *, reason: str)-> None:
    clinic.crm_health_status = "auth_failed"
    clinic.crm_health_reason = reason
    clinic.crm_health_changed_at = now()

def mark_crm_health_ok(clinic: RegisteredClinics) -> None:
    clinic.crm_health_status = "ok"
    clinic.crm_health_reason = None
    clinic.crm_health_changed_at = now()
