"""Which dental system a clinic uses, and its adapter.

Every clinic uses OpenDental today. Its keys are on the clinic's "practice" connection
(clinic_integrations). A new system adds a branch here, chosen from that connection's
provider, and nothing else in the core changes.
"""
from collections.abc import Mapping

from app.integrations.practice.ports import PracticeSystem
from app.models.entities import RegisteredClinics
from app.services.clinic_connections import CREDENTIAL_NAMES, PRACTICE, credential


def practice_system_for(clinic: RegisteredClinics, *, keys: Mapping[str, str] | None = None) -> PracticeSystem:
    """The clinic's dental system, with its saved keys, or with keys the settings page checks
    before saving them. Raises CredentialsRejected when the keys cannot be used."""
    from app.integrations.practice.opendental.adapter import OpenDentalPractice
    from app.integrations.practice.opendental.client import openDentalApi
    if keys is None:
        saved = clinic.connection(PRACTICE)
        keys = {name: credential(saved, name) for name in CREDENTIAL_NAMES["opendental"]}
    return OpenDentalPractice(openDentalApi(clinic, keys))


def practice_system_name(clinic: RegisteredClinics) -> str:
    """How the clinic's dental system is named to its staff."""
    return "OpenDental"
