"""Compatibility alias for app.integrations.practice.opendental.client.

Edit the canonical module there; this path stays for existing imports and patches.
Aliasing the module keeps class identities and patched globals shared.
"""
import sys
from app.integrations.practice.opendental import client as _implementation

sys.modules[__name__] = _implementation
