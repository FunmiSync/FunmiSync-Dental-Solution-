"""Which dental system a clinic uses, and its adapter.

Each clinic chose its dental system at registration (emr_type), as it chose its CRM: it is the
provider of the clinic's "practice" connection (clinic_integrations), which also holds its
keys. Nothing here fixes it. Adding a dental system means writing its adapter, listing it in
_SYSTEMS (and its webhook reader in _EVENTS, if it sends one) and its key names in
clinic_connections.CREDENTIAL_NAMES; nothing else in the core changes. The frontend offers only
the systems listed here.
"""
from collections.abc import Mapping

from app.domain import dental_systems

from app.integrations.practice.nexhealth.adapter import INSTALLED_SYSTEMS
from app.integrations.practice.nexhealth.events import NexHealthEvents
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.integrations.practice.opendental.events import OpenDentalEvents
from app.integrations.practice.ports import (
    PracticeEvents, PracticeFeed, PracticeInsurance, PracticeSystem, PracticeVerification,
)
from app.models.entities import RegisteredClinics
from app.services.clinic_connections import CREDENTIAL_NAMES, OLD_CLINICS_DENTAL_SYSTEM, PRACTICE, credential

# Each dental system's adapter, by the provider name a clinic registers with. The adapter's
# class gives its name as staff know it (name) and builds it for a clinic (for_clinic).
_SYSTEMS = {"opendental": OpenDentalPractice, **{system.provider: system for system in INSTALLED_SYSTEMS}}
# Each dental system's change reader, by the same name: its webhook's (/webhook/practice/<name>/<clinic
# id>), or what FumiSync reads of it (services.practice_polling).
_EVENTS: dict[str, PracticeEvents] = {
    events.name: events
    for events in (OpenDentalEvents(), *(NexHealthEvents(system.provider) for system in INSTALLED_SYSTEMS))}
assert {system.provider for system in INSTALLED_SYSTEMS} == dental_systems.INSTALLED_SYSTEMS


def practice_provider(clinic: RegisteredClinics) -> str:
    """The dental system the clinic registered with."""
    connection = clinic.connection(PRACTICE)
    return connection.provider if connection is not None else OLD_CLINICS_DENTAL_SYSTEM


def practice_keys(clinic: RegisteredClinics) -> dict[str, str | None]:
    """The clinic's saved dental-system keys, readable, by name (None: missing or unreadable)."""
    saved = clinic.connection(PRACTICE)
    return {name: credential(saved, name) for name in CREDENTIAL_NAMES.get(practice_provider(clinic), ())}


def practice_system_for(clinic: RegisteredClinics, *, keys: Mapping[str, str] | None = None) -> PracticeSystem:
    """The clinic's dental system, with its saved keys, or with keys the settings page checks
    before saving them. Raises CredentialsRejected when the keys cannot be used, and
    LookupError when FumiSync has no adapter for the system the clinic registered with."""
    provider = practice_provider(clinic)
    system = _SYSTEMS.get(provider)
    if system is None:
        raise LookupError(f"FumiSync has no adapter for the dental system {provider!r}")
    return system.for_clinic(clinic, practice_keys(clinic) if keys is None else keys)


def practice_feed_for(clinic: RegisteredClinics, *, keys: Mapping[str, str | None] | None = None,
                      allow_switched_off: bool = False) -> PracticeFeed | None:
    """The clinic's dental system as a sender of its changes; None when it cannot be told where to
    send them. keys: other than the saved ones (the old keys, to stop what they set up).
    allow_switched_off: only to stop a switched-off clinic's changes. Raises as practice_system_for."""
    provider = practice_provider(clinic)
    system = _SYSTEMS.get(provider)
    if system is None:
        raise LookupError(f"FumiSync has no adapter for the dental system {provider!r}")
    built = system.for_clinic(clinic, practice_keys(clinic) if keys is None else keys,
                              allow_switched_off=allow_switched_off)
    return built if isinstance(built, PracticeFeed) else None


def reads_insurance(provider: str) -> bool:
    """FumiSync can read a patient's insurance from this dental system."""
    system = _SYSTEMS.get((provider or "").strip().lower())
    return system is not None and issubclass(system, PracticeInsurance)


def writes_verification(provider: str) -> bool:
    """FumiSync can write "eligibility last verified" to a patient's plan in this dental system."""
    system = _SYSTEMS.get((provider or "").strip().lower())
    return system is not None and issubclass(system, PracticeVerification)


def practice_events_for(provider: str) -> PracticeEvents | None:
    """The webhook reader of a dental system, by its provider name; None when it sends none."""
    return _EVENTS.get((provider or "").strip().lower())


def practice_system_name(clinic: RegisteredClinics) -> str:
    """How the clinic's dental system is named to its staff: its adapter's name, or the name it
    registered with when FumiSync has no adapter for it. Never raises."""
    return system_name(practice_provider(clinic))


def system_name(provider: str) -> str:
    """How a dental system is named to staff, by its provider name (practice_system_name's)."""
    system = _SYSTEMS.get(provider)
    return system.name if system is not None else provider


def installed_system(clinic: RegisteredClinics) -> bool:
    """The clinic's dental system is reached through a program on its server, linked by FumiSync's
    team: the clinic types no keys, and FumiSync reads its changes (practice_polling)."""
    return dental_systems.is_installed(practice_provider(clinic))


def sends_changes(provider: str) -> bool:
    """FumiSync can tell this dental system to send its changes, and read them: the systems a
    DSO can share one database of (shared_practice_changes)."""
    system = _SYSTEMS.get((provider or "").strip().lower())
    return (system is not None and issubclass(system, PracticeFeed)
            and practice_events_for(provider) is not None)
