"""Which registry FumiSync reads a clinic's NPI from.

One for every clinic: the US national registry (NPPES), which is the list insurers themselves
read. Another source means writing its adapter and returning it here; nothing else changes.
"""
from app.integrations.npi.nppes.adapter import NppesRegistry
from app.integrations.npi.ports import NpiRegistry

_REGISTRY = NppesRegistry()


def npi_registry() -> NpiRegistry:
    return _REGISTRY
