"""Which clock a clinic's CRM keeps its appointment times on.

The CRM's workflow writes each change's date and times on its account's clock (a GoHighLevel
location's timezone), and we read them on the clinic's (booking_rules.appointment_window). If
the two clocks differ, every change is booked hours off. Registration asks before it saves a
clinic; the clinic's line asks again before it sends anything, because the account's timezone
can be changed later, in the CRM.
"""
import logging

from app.domain.errors import IntegrationError
from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
from app.integrations.crm.ports import CrmAdapter
from app.services.clinic_time import is_timezone

logger = logging.getLogger(__name__)


async def crm_timezone(crm: CrmAdapter, *, api_key: str, account_ref: str, log_extra: dict) -> str | None:
    """The timezone the CRM account keeps its appointment times in, or None when the CRM cannot
    say: slow, down, the key refused, or no real timezone in its reply. That is logged, with
    log_extra, so a clock left unchecked can be found."""
    try:
        name = await crm.account_timezone(api_key=api_key, account_ref=account_ref)
    except (IntegrationError, CircuitBreakerOpenError) as exc:
        logger.warning("Clinic timezone not checked: the CRM could not be asked",
                       extra={**log_extra, "reason": type(exc).__name__})
        return None
    if not is_timezone(name):
        logger.warning("Clinic timezone not checked: the CRM gave no usable timezone",
                       extra={**log_extra, "crm_timezone": name})
        return None
    return name
