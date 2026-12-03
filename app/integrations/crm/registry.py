"""Which adapter handles a CRM, by the name in its webhook URL (/webhook/<name>/<clinic id>).

Adding a CRM means writing its adapter and listing it here; the webhook route, the line
and everything after it stay as they are.
"""
from app.integrations.crm.ghl.adapter import GhlCrm
from app.integrations.crm.ports import CrmAdapter

_ADAPTERS: dict[str, CrmAdapter] = {adapter.name: adapter for adapter in (GhlCrm(),)}


def crm_adapter_for(crm_type: str) -> CrmAdapter | None:
    return _ADAPTERS.get((crm_type or "").strip().lower())
