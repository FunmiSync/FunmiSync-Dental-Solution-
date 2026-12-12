"""The CRM contact for a dental-system patient: the mirror of patient_creation, for changes that go
from the dental system to the CRM (owner, 2026-12-07).

1. Our link: the patients row that holds both the patient's number and the contact's id. Most
   changes stop here, with nothing asked of either system.
2. The CRM, by last name and mobile phone (E.164), then the same person among them (same_person):
   the first name agrees too, and the birth date when both systems have one. A family shares
   a phone: Ann Cole's appointment must never be booked under Bob Cole's contact (Codex review
   #7, 2026-12-11). One is linked; two or more need a person.
3. None of them is the patient: the contact is added, from the patient's details in the dental
   system, even when another person's contact has that phone (owner, 2026-12-11: a child booked
   on a parent's phone gets their own contact). At worst a nickname (Bob, Robert) makes a second
   contact for one person, for the clinic to merge; never another person's.

A patient with no mobile phone, first name or last name in the dental system is not matched or
added (owner, 2026-12-08): without them FumiSync cannot tell whose contact it is, and a contact
added without a phone would become a second contact once the patient's real one turns up. The
clinic adds what is missing.

A contact is added through the operation journal (external_operations), as a booking is: what is
sent is written down first (Codex review, 2026-12-08). If the CRM's answer is lost, the next try
looks for that contact by the details sent, before anything else. A CRM may list a new contact in
its searches late, so "not listed" is only taken as not added once CRM_NOT_DONE_AFTER has passed;
until then the change waits. So a lost answer never adds the contact twice.
"""
import logging
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select

from app.domain.operations import OutcomeNeedsPerson, OutcomeNotKnownYet
from app.domain.phone import e164
from app.integrations.crm.ports import CrmAccount, CrmContact, NewContact
from app.integrations.practice.ports import PracticeSystem
from app.models.entities import Patients, RegisteredClinics
from app.security.encryption import decode_secret, encrypt_secret, fingerprint_value, hash_lookup
from app.services.appointment_service import PATIENT_MATCH, ClinicProblem, call_practice
from app.services.clinic_health import as_utc
from app.services.external_operations import ExternalOperations, stored_request

logger = logging.getLogger(__name__)

# ClinicProblem codes (shown in alerts; they name the kind of problem, never a vendor).
CONTACT_NO_PHONE = "contact_no_phone"
CONTACT_MATCH = "contact_match"

CONTACT_CREATE = "crm_contact_create"  # the journal's action for a contact added to the CRM
# Something added to the CRM whose answer was lost, and that the CRM does not list, is only taken
# as not made once this long has passed since it was sent: a CRM may list a new contact or
# appointment late. Until then the change waits and looks again every couple of minutes
# (OutcomeNotKnownYet), without using a retry. To be checked against the CRM in the pilot.
CRM_NOT_DONE_AFTER = timedelta(minutes=10)


def _words(name: str | None) -> str:
    """A name as compared: case and spacing ignored."""
    return " ".join(str(name or "").casefold().split())


def same_person(contact: CrmContact, *, first_name: str, birth_date: str | None) -> bool:
    """Whether a CRM contact found by the patient's last name and mobile phone is the patient: the
    first name agrees too, and the birth date when both systems have one (Codex review #7,
    2026-12-11). The phone alone is not enough: a family shares one."""
    if not _words(first_name) or _words(contact.first_name) != _words(first_name):
        return False
    return not (contact.birth_date and birth_date) or contact.birth_date == birth_date


class ContactService:
    def __init__(self, db, clinic: RegisteredClinics, practice: PracticeSystem, crm: CrmAccount, *, crm_name: str,
                 call_crm):
        """call_crm(call, operation=...): awaits one CRM call, turning its failures into the core's
        outcomes (CrmAppointmentService._call_crm)."""
        self.db = db
        self.clinic = clinic
        self.practice = practice
        self.crm = crm
        self.crm_name = crm_name
        self.call_crm = call_crm
        self.operations = ExternalOperations(db)

    async def resolve_contact(self, patient_id: int, *, appointment: str) -> tuple[UUID, str]:
        """(our patients row id, the CRM's contact id) for the dental system's patient.

        appointment: the appointment being copied, as staff would find it ("2026-12-01 09:00 to
        09:30, Scheduled"). Alerts name it, never the patient: they are emailed."""
        linked = await self.db.scalar(select(Patients).filter_by(clinic_id=self.clinic.id, pat_num=patient_id).limit(1))
        if linked is not None:
            return linked.id, decode_secret(linked.contact_id)

        system = self.practice.name
        subject = f"patient:{hash_lookup(str(patient_id))}"
        details = await call_practice(self.practice, self.clinic, self.practice.patient(patient_id),
                                      operation="read_patient")
        if details is None:
            raise ClinicProblem(PATIENT_MATCH, f"{system} no longer has the patient of the appointment {appointment}, "
                                f"so it cannot be copied to {self.crm_name}.", subject=subject)
        phone = e164(details.mobile_phone)
        if phone is None or not _words(details.last_name) or not _words(details.first_name):
            raise ClinicProblem(CONTACT_NO_PHONE, f"The patient of the appointment {appointment} has no mobile phone "
                                f"(or no first or last name) in {system} that FumiSync can read, so they cannot be "
                                f"matched to a {self.crm_name} contact. Add what is missing in {system}; their next "
                                f"appointment change then goes to {self.crm_name}.", subject=subject)

        key = self._create_key(patient_id)
        contact_ref = await self._added_earlier(key, appointment=appointment, subject=subject)
        if contact_ref is None:
            matches = await self._find(details.last_name, phone, first_name=details.first_name,
                                       birth_date=details.birth_date or None, appointment=appointment, subject=subject)
            contact_ref = matches[0].contact_ref if matches else await self._add(key, patient_id, details, phone)
        return await self._link(patient_id, contact_ref, details=details, phone=phone, appointment=appointment,
                                subject=subject, key=key)

    def _create_key(self, patient_id: int) -> str:
        return f"{CONTACT_CREATE}:{self.clinic.id}:{patient_id}"

    async def _find(self, last_name: str, phone: str, *, first_name: str, birth_date: str | None, appointment: str,
                    subject: str) -> list:
        """The patient's contact in the CRM: none or one (more need a person). Searched by last name
        and mobile phone; of those, only the same person counts (same_person)."""
        found = await self.call_crm(self.crm.find_contacts(last_name=last_name, phone=phone),
                                    operation="find_contacts")
        matches = [contact for contact in found if same_person(contact, first_name=first_name, birth_date=birth_date)]
        if len(matches) > 1:
            raise ClinicProblem(CONTACT_MATCH, f"{len(matches)} {self.crm_name} contacts share the name and mobile "
                                f"phone of the patient of the appointment {appointment}, so FumiSync cannot tell "
                                f"which one is theirs. Merge them in {self.crm_name}.", subject=subject)
        return matches

    async def _added_earlier(self, key: str, *, appointment: str, subject: str) -> str | None:
        """The contact an earlier try added but never linked (its answer was lost, or the worker
        stopped before saving the link); None when no earlier try is pending (never tried, or
        settled as not added).

        Looked for by the details that try sent (kept in the journal), never by today's: they may
        have been corrected since, and a search by them would miss it. Raises OutcomeNotKnownYet
        while it is too early to tell."""
        confirmed = await self.operations.confirmed_result(key)
        if confirmed and confirmed.get("contact_ref"):
            return confirmed["contact_ref"]  # known added (its answer, or a person); never linked
        operation = await self.operations.get(key)
        if not self.operations.unknown(operation):
            return None
        sent = stored_request(operation) or {}
        if not sent.get("last_name") or not sent.get("phone") or not sent.get("first_name"):
            raise OutcomeNeedsPerson(f"An earlier try to add the contact in {self.crm_name} got no answer, and what "
                                     "it sent was not kept")
        matches = await self._find(sent["last_name"], sent["phone"], first_name=sent["first_name"],
                                   birth_date=sent.get("birth_date"), appointment=appointment, subject=subject)
        if matches:
            await self.operations.settle_from_provider_read(
                operation, result={"contact_ref": matches[0].contact_ref},
                evidence=f"{self.crm_name} lists one contact with the name and phone it sent")
            return matches[0].contact_ref
        if datetime.now(timezone.utc) - as_utc(operation.created_at) < CRM_NOT_DONE_AFTER:
            raise OutcomeNotKnownYet(f"An earlier try to add the contact in {self.crm_name} got no answer and the "
                                     "contact is not listed there yet; it is looked for again shortly")
        await self.operations.settle_from_provider_read(
            operation, result=None, evidence=f"{self.crm_name} lists no contact with the name and phone it sent")
        return None

    async def _add(self, key: str, patient_id: int, details, phone: str) -> str:
        """Add the patient as a contact, through the journal: what is sent is written down first."""
        contact = NewContact(first_name=details.first_name, last_name=details.last_name, phone=phone,
                             email=details.email or None, birth_date=details.birth_date or None)

        async def create() -> dict:
            return {"contact_ref": await self.crm.create_contact(contact)}
        result = await self.call_crm(self.operations.execute(
            key=key, resource_id=uuid5(NAMESPACE_URL, f"{self.clinic.id}:practice-patient:{patient_id}"),
            action=CONTACT_CREATE, request={"first_name": contact.first_name, "last_name": contact.last_name,
                                            "phone": phone, "email": contact.email, "birth_date": contact.birth_date},
            call=create), operation="create_contact")
        logger.info("CRM contact added for a dental-system patient",
                    extra={"clinic_id": str(self.clinic.id), "contact_ref": fingerprint_value(result["contact_ref"])})
        return result["contact_ref"]

    async def _link(self, patient_id: int, contact_ref: str, *, details, phone: str, appointment: str,
                    subject: str, key: str) -> tuple[UUID, str]:
        """Save the link. A contact the journal holds is closed there in the same commit, so
        neither is ever saved without the other."""
        row = await self.db.scalar(select(Patients).filter_by(clinic_id=self.clinic.id,
                                                              contact_id_hash=hash_lookup(contact_ref)).limit(1))
        if row is not None:
            if row.pat_num is None:
                # A CRM booking for this contact is adding the patient to the dental system right now;
                # once that settles, this change finds the link.
                raise OutcomeNotKnownYet("The contact's patient is still being added to the dental system")
            if row.pat_num != patient_id:
                raise ClinicProblem(CONTACT_MATCH, f"The {self.crm_name} contact with the last name and mobile phone "
                                    f"of the patient of the appointment {appointment} is already linked to another "
                                    f"{self.practice.name} patient, so FumiSync did not link it again. Check for a "
                                    f"duplicate patient in {self.practice.name}.", subject=subject)
            await self._close(key)
            await self.db.commit()
            return row.id, contact_ref
        await self._close(key)
        row = Patients(contact_id=encrypt_secret(contact_ref), contact_id_hash=hash_lookup(contact_ref),
                       FName=encrypt_secret(details.first_name) if details.first_name else None,
                       LName=encrypt_secret(details.last_name), Gender=encrypt_secret("Unknown"),
                       phone=encrypt_secret(phone), email=encrypt_secret(details.email) if details.email else None,
                       clinic_id=self.clinic.id, pat_num=patient_id)
        self.db.add(row)
        await self.db.commit()  # the clinic's line runs one change at a time: nothing else links meanwhile
        return row.id, contact_ref

    async def _close(self, key: str) -> None:
        """Mark the journal's contact as linked (and forget the details it sent), when it holds one
        not linked yet. The caller commits."""
        operation = await self.operations.get(key)
        if operation is not None and operation.state == "succeeded":
            await self.operations.mark_applied(key)
