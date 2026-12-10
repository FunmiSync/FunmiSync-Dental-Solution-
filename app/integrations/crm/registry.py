"""Which adapter handles a CRM, by the name in its webhook URL (/webhook/<name>/<clinic id>).

Adding a CRM means writing its adapter and listing it here; the webhook route, the line
and everything after it stay as they are.
"""
from app.domain.errors import CredentialsRejected
from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ports import CrmAccount, CrmAdapter
from app.services.clinic_connections import CRM, credential

_ADAPTERS: dict[str, CrmAdapter] = {adapter.name: adapter for adapter in (GhlCrm(),)}


def crm_adapter_for(crm_type: str) -> CrmAdapter | None:
    return _ADAPTERS.get((crm_type or "").strip().lower())


def crm_name(crm_type: str) -> str:
    """How the clinic's CRM is named to people: its adapter's name, or the name it was registered
    with when FumiSync has no adapter for it."""
    adapter = crm_adapter_for(crm_type)
    return adapter.display_name if adapter is not None else crm_type


def crm_account_for(clinic) -> CrmAccount:
    """The clinic's CRM account, with its saved key, to read and write in. Raises LookupError when
    FumiSync has no adapter for the clinic's CRM, and CredentialsRejected when its key or account
    is missing or cannot be read."""
    adapter = crm_adapter_for(clinic.crm_type)
    if adapter is None:
        raise LookupError(f"FumiSync has no adapter for the CRM {clinic.crm_type!r}")
    connection = clinic.connection(CRM)
    api_key = credential(connection, "api_key")
    account_ref = connection.account_ref if connection is not None else None
    if not api_key or not account_ref:
        raise CredentialsRejected(f"The clinic's {adapter.display_name} key or location is missing or cannot be read")
    return adapter.account(api_key=api_key, account_ref=account_ref, timezone=clinic.clinic_timezone)
