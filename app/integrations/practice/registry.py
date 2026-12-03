"""Which dental system a clinic uses, and its adapter.

Every clinic uses OpenDental today (its keys are on registered_clinics). A new system
adds a branch here, chosen from the clinic's settings, and nothing else in the core changes.
"""
from app.integrations.practice.ports import PracticeSystem
from app.models.entities import RegisteredClinics


def practice_system_for(clinic: RegisteredClinics) -> PracticeSystem:
    """The clinic's dental system. Raises CredentialsRejected when its keys cannot be used."""
    from app.integrations.practice.opendental.adapter import OpenDentalPractice
    from app.integrations.practice.opendental.client import openDentalApi
    return OpenDentalPractice(openDentalApi(clinic))


def practice_system_name(clinic: RegisteredClinics) -> str:
    """How the clinic's dental system is named to its staff."""
    return "OpenDental"
