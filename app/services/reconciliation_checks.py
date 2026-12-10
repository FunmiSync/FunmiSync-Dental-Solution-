"""Ask the dental system, read-only, whether a stuck action really happened (and close a top-up
start that never got ToroForge's answer).

Each check answers with a Finding:
- HAPPENED  exactly one provider record matches, so its id is reused;
- NOT_DONE  the provider shows nothing after long enough that it would have shown;
- WAITING   nothing shows yet, but it is too early to call it not done;
- UNCLEAR   anything else (several matches, a near match, a provider error). A person decides.

The checks never write to a provider. reconciliation_service applies the answer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.errors import IncompleteAnswer
from app.models.entities import (
    Appointments, ExternalOperation, Patients, PaymentTransaction, RegisteredClinics,
)
from app.services.billing_service import money_amount_string
from app.services.clinic_time import zone
from app.services.external_operations import stored_request

HAPPENED, NOT_DONE, WAITING, UNCLEAR = "happened", "not_done", "waiting", "unclear"

# Silence from a provider only means "not done" once this much time has passed:
# Toronet and OpenDental show a completed action within minutes.
NOT_DONE_AFTER = timedelta(hours=1)
# OpenDental answers or gives up within seconds (our client stops waiting after 15), so a
# booking or patient that is still missing after this long was not created. A shorter wait
# matters here: the clinic's later changes to that appointment wait until it is settled.
PRACTICE_NOT_DONE_AFTER = timedelta(minutes=10)
OPENDENTAL_NOT_DONE_AFTER = PRACTICE_NOT_DONE_AFTER  # its old name, kept for existing imports
# A patient search that cannot be read in full: never matched from part of it.
TOO_MANY_PATIENTS = "The dental system has more patients with this last name and birth date than can be read"
# A booking that timed out may have landed and then been moved by staff before anyone looked.
# Look for appointments entered this long before it was sent: the dental system's clock and
# ours may differ, and erring early only means a person checks.
ENTERED_MARGIN = timedelta(hours=1)


@dataclass(frozen=True)
class Finding:
    outcome: str
    evidence: str
    fields: dict[str, str] = field(default_factory=dict)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def money(amount_minor: int, currency: str) -> str:
    return f"{money_amount_string(amount_minor=amount_minor, currency=currency)} {currency}"


def not_done_or_wait(age: timedelta, evidence: str, *, after: timedelta = NOT_DONE_AFTER) -> Finding:
    if age < after:
        wait = "an hour" if after == timedelta(hours=1) else f"{int(after.total_seconds() // 60)} minutes"
        return Finding(WAITING, f"{evidence} so far; it is closed as not done once it is {wait} old")
    return Finding(NOT_DONE, evidence)


def _requested(request: dict) -> tuple:
    """(patient id, chair, start "YYYY-MM-DD HH:MM:SS") of a stored create request, in either
    shape: the core's (patient_id, chair, start), or the OpenDental body (PatNum, Op,
    AptDateTime) the journal kept before the dental-system port existed."""
    patient = request.get("patient_id", request.get("PatNum"))
    chair = request.get("chair", request.get("Op"))
    start = str(request.get("start") or request.get("AptDateTime") or "")[:19]
    return patient, chair, start


def appointment_to_look_for(request: dict | None) -> tuple[int, date] | None:
    """(chair, day) to read from the dental system for a create request; None if its details were not kept."""
    if not request:
        return None
    patient, chair, start = _requested(request)
    if not start or chair in (None, "") or patient in (None, ""):
        return None
    try:
        return int(chair), datetime.strptime(start[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def is_same_patient(match, *, first_name, last_name, birth_date) -> bool:
    """The identity rule for patients: first name, last name and birth date all agree, ignoring
    case and spacing. match: a PatientMatch from the dental system."""
    def normalized(value):
        return " ".join(str(value or "").casefold().split())
    return (normalized(match.first_name) == normalized(first_name)
            and normalized(match.last_name) == normalized(last_name)
            and match.birth_date == birth_date)


def patient_to_look_for(request: dict | None) -> tuple[str, str] | None:
    """(last name, birth date) to search the dental system by for a stored patient-create
    request; None if its details were not kept."""
    if not request or not request.get("LName") or not request.get("Birthdate"):
        return None
    return request["LName"], request["Birthdate"]


def created_patient_finding(matches: list, request: dict, age: timedelta) -> Finding:
    """Did a patient create that timed out add the patient it sent? Used by the automatic check
    and by patient matching. Judged by the request kept in the journal, never by the CRM's
    current details, which may have been corrected since. matches: the dental system's
    patients with the request's last name and birth date."""
    candidates = [match for match in matches or [] if is_same_patient(
        match, first_name=request.get("FName"), last_name=request["LName"], birth_date=request["Birthdate"])]
    if len(candidates) == 1 and candidates[0].patient_id:
        return Finding(HAPPENED, f"The dental system has the patient: PatNum {candidates[0].patient_id}",
                       {"PatNum": str(candidates[0].patient_id)})
    if candidates or matches:
        return Finding(UNCLEAR, "The dental system has similar patients; a person must pick one")
    return not_done_or_wait(age, "The dental system has no such patient", after=PRACTICE_NOT_DONE_AFTER)


def created_appointment_finding(bookings: list, request: dict, age: timedelta) -> Finding:
    """Did a create that timed out land in the dental system? Used by the automatic check and
    by the booking itself. bookings: the ChairBookings of that chair and day."""
    patient, _, when = _requested(request)
    matches = [booking for booking in bookings or []
               if str(booking.patient_id) == str(patient)
               and booking.start.strftime("%Y-%m-%d %H:%M:%S") == when and booking.appointment_id]
    if len(matches) == 1:
        return Finding(HAPPENED, f"The dental system has the appointment at {when}: AptNum {matches[0].appointment_id}",
                       {"AptNum": str(matches[0].appointment_id)})
    if matches:
        return Finding(UNCLEAR, f"The dental system has {len(matches)} appointments for this patient at {when}")
    return not_done_or_wait(age, f"The dental system has no appointment for this patient at {when}",
                            after=PRACTICE_NOT_DONE_AFTER)


async def look_elsewhere_for_patient(db: AsyncSession, clinic: RegisteredClinics, not_found: Finding, request: dict,
                                     *, sent_at: datetime,
                                     read_patient_bookings: Callable[[int], Awaitable[list | None]]) -> Finding:
    """A booking missing from the slot it was made in is only not done if it is nowhere else.

    Called once the slot check says NOT_DONE. Reads all of the patient's appointments: any
    entered since the booking was sent (or with no entry time) that this app did not book
    itself could be the missing one, moved by staff, so a person decides. Otherwise, and
    only then, it was not made. read_patient_bookings: the PracticeSystem's
    patient_bookings, called the caller's way."""
    patient = _requested(request)[0]
    try:
        patient_id = int(patient)
    except (TypeError, ValueError):
        return Finding(UNCLEAR, f"{not_found.evidence}; the patient's number is unreadable, so a person must check")
    bookings = await read_patient_bookings(patient_id)
    if bookings is None:
        return Finding(UNCLEAR, f"{not_found.evidence}, and the patient's other appointments could not all be "
                                "read; a person must check")
    # The dental system's times are the clinic's local wall-clock times.
    since = as_utc(sent_at).astimezone(zone(clinic.clinic_timezone)).replace(tzinfo=None) - ENTERED_MARGIN
    recent = [booking for booking in bookings
              if booking.appointment_id and (booking.entered_at is None or booking.entered_at >= since)]
    ours = set((await db.scalars(select(Appointments.AptNum).where(
        Appointments.clinic_id == clinic.id,
        Appointments.AptNum.in_([booking.appointment_id for booking in recent])))).all()) if recent else set()
    unexplained = [booking for booking in recent if booking.appointment_id not in ours]
    if unexplained:
        numbers = ", ".join(str(booking.appointment_id) for booking in unexplained[:5])
        return Finding(UNCLEAR, f"{not_found.evidence}, but it has {len(unexplained)} other appointment(s) for this "
                                f"patient entered since the booking was sent (AptNum {numbers}). Staff may have "
                                "moved it there: a person must check")
    return Finding(NOT_DONE, f"{not_found.evidence}, nor any other appointment for this patient since it was sent")


class ProviderChecks:
    """Read-only provider questions for each kind of stuck action."""

    def __init__(self, db: AsyncSession, *, payments, practice_for: Callable[[RegisteredClinics], Any]) -> None:
        self.db = db
        self.payments = payments            # ToroForgePaymentClient
        self.practice_for = practice_for    # the clinic's PracticeSystem (app.integrations.practice)

    async def check(self, item) -> Finding:
        if item.kind == "funding_start":
            return self.funding_start(item, await self.db.get(PaymentTransaction, item.id))
        operation = await self.db.get(ExternalOperation, item.id)
        check = {
            "patient_create": self.patient_create,
            "appointment_create": self.appointment_create,
        }.get(item.action)
        if operation is None or check is None:
            return Finding(UNCLEAR, "Not checked automatically; a person must check the provider")
        return await check(item, operation)

    # ------------------------------------------------------------ ToroForge

    def funding_start(self, item, payment: PaymentTransaction | None) -> Finding:
        """A top-up start cut off before ToroForge's answer came back (the API restarting mid-call).
        Without the payment's id its checkout link was never shown, so nobody can have paid it
        (owner, 2026-12-10): after the usual wait it is closed as not started. Since every top-up
        is paid into FumiSync's one project wallet, its payment list could not say whose it was."""
        if payment is None:
            return Finding(UNCLEAR, "The payment is missing")
        return not_done_or_wait(item.age, "ToroForge's answer never came back, so nobody got this payment's link")

    # ----------------------------------------------------------- OpenDental

    async def patient_create(self, item, operation: ExternalOperation) -> Finding:
        patient = await self.db.get(Patients, operation.resource_id)
        if patient is None:
            return Finding(UNCLEAR, "The patient row is missing")
        if patient.pat_num:
            return Finding(HAPPENED, f"A later attempt already linked OpenDental patient {patient.pat_num}",
                           {"PatNum": str(patient.pat_num)})
        request = stored_request(operation)
        lookup = patient_to_look_for(request)
        if lookup is None:
            return Finding(UNCLEAR, "Started before request details were kept; a person must check OpenDental")
        clinic = await self.db.get(RegisteredClinics, patient.clinic_id)
        if clinic is None:
            return Finding(UNCLEAR, "The clinic is missing")
        last_name, birth_date = lookup
        try:
            matches = await self.practice_for(clinic).find_patients(last_name=last_name, birth_date=birth_date)
        except IncompleteAnswer:
            # Not an error to try again on the next run: the list stays this long.
            return Finding(UNCLEAR, f"{TOO_MANY_PATIENTS}; a person must pick one")
        return created_patient_finding(matches, request, item.age)

    async def appointment_create(self, item, operation: ExternalOperation) -> Finding:
        request = stored_request(operation)
        lookup = appointment_to_look_for(request)
        if lookup is None:
            return Finding(UNCLEAR, "Started before request details were kept; a person must check OpenDental")
        clinic = await self.db.get(RegisteredClinics, UUID(operation.operation_key.split(":")[1]))
        if clinic is None:
            return Finding(UNCLEAR, "The clinic is missing")
        chair, day = lookup
        practice = self.practice_for(clinic)
        finding = created_appointment_finding(await practice.chair_bookings(chair, day) or [], request, item.age)
        if finding.outcome == NOT_DONE:
            finding = await look_elsewhere_for_patient(self.db, clinic, finding, request, sent_at=operation.created_at,
                                                       read_patient_bookings=practice.patient_bookings)
        return finding
