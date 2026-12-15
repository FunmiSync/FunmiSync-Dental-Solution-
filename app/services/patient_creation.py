"""Matching a CRM contact to one patient in the clinic's dental system, or adding them."""
from app.domain.errors import IncompleteAnswer, ProviderBusy, RequestRefused
from app.integrations.practice.ports import PracticeSystem
from app.services.external_operations import ExternalOperations, OutcomeNeedsPerson, OutcomeNotKnownYet, stored_request
from app.services.reconciliation_checks import (
    HAPPENED, NOT_DONE, TOO_MANY_PATIENTS, WAITING, as_utc, created_patient_finding, is_same_patient,
    patient_to_look_for,
)
from datetime import date, datetime, timezone
from sqlalchemy import select
from app.models.entities import Patients
from app.schemas.api import patient_model
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app.security.encryption import encrypt_secret, fingerprint_value, hash_lookup
import logging
from uuid import UUID

log = logging.getLogger(__name__)


class PatientMatchError(RequestRefused):
    """The CRM contact cannot be matched to one patient in the dental system; the clinic must sort it out."""

class PatientService():
    def __init__(self, db, practice: PracticeSystem, clinic_id: UUID ):
        self.operations = ExternalOperations(db)
        self.practice = practice
        self.db = db 
        self.clinic_id = clinic_id
        # resolve_patnum added the patient to the dental system (now, or an earlier try of this
        # booking did): the dental system had no such patient, so the visit is their first.
        self.added_patient = False

    async def reserve_patient(self, contact_id : str,   pat : patient_model ):
        contact_hash = hash_lookup(contact_id)
        row = await self.db.scalar(select(Patients).filter_by(contact_id_hash=contact_hash, clinic_id=self.clinic_id).limit(1))
        if row:
            return row 
        
        row = Patients(
            contact_id = encrypt_secret(contact_id),
            contact_id_hash=contact_hash,
            FName = encrypt_secret(pat.FName) if pat.FName else None,
            LName = encrypt_secret(pat.LName) if pat.LName else None,
            Gender = encrypt_secret(pat.Gender or "Unknown"),
            phone = encrypt_secret(pat.WirelessPhone or ""),
            email = encrypt_secret(str(pat.Email)) if pat.Email else None,
            clinic_id = self.clinic_id,
            pat_num = None
        )

        try:
            self.db.add(row)
            await self.db.commit()
            await self.db.refresh(row)
            return row 
        
        except IntegrityError:
            await self.db.rollback()
            row = (
                await self.db.scalar(select(Patients)
                .filter_by(clinic_id=self.clinic_id, contact_id_hash=contact_hash).limit(1))
            ) 
            return row
        
    async def finalize_into_db(self, row: Patients, pat_num):
        try:
            row.pat_num = pat_num
            await self.db.commit()
            return(row.id, pat_num)
        except IntegrityError:
            await self.db.rollback()
            existing = (
                await self.db.scalar(select(Patients)
                .filter_by(clinic_id=self.clinic_id, pat_num=pat_num).limit(1))
            )
            if existing:
                raise PatientMatchError("Patient is already linked to another contact; manual resolution is required")
            raise

        except SQLAlchemyError:
            await self.db.rollback()
            raise


    async def _confirmed_earlier_create(self, key: str) -> int | None:
        """The PatNum an earlier attempt is known to have added (from the system's answer, a
        person, or the automatic check) when our row never got it: the worker stopped between
        the journal's record and the row's update. Checked before anything else: the CRM's
        details may have changed since, so a search would miss him and a new attempt would be
        refused as a different request under the same key."""
        result = await self.operations.confirmed_result(key)
        if not result or result.get("PatNum") is None:
            return None
        await self.operations.mark_applied(key)  # committed with the patient row by finalize_into_db
        return int(result["PatNum"])

    async def _settle_earlier_create(self, key: str, contact_id: str) -> int | None:
        """If an earlier attempt to add this patient timed out, find out what it did before
        anything else, by the details it sent (kept in the journal). The CRM's details may have
        been corrected since, and searching by them would miss the patient that attempt added.

        Returns the PatNum it added; None when there was no such attempt, or it is now settled
        as not done (the attempt is retired, so a new one may go). Raises OutcomeNotKnownYet
        while it is too early to tell, OutcomeNeedsPerson when the records do not settle it."""
        operation = await self.operations.get(key)
        if not self.operations.unknown(operation):
            return None
        request = stored_request(operation)
        lookup = patient_to_look_for(request)
        if lookup is None:
            raise OutcomeNeedsPerson("An earlier attempt to add this patient timed out before its details were kept")
        last_name, birth_date = lookup
        matches = await self._find_patients(last_name, birth_date, contact_id)
        if matches is None:
            raise OutcomeNeedsPerson(f"An earlier attempt to add this patient timed out. {TOO_MANY_PATIENTS}")
        finding = created_patient_finding(matches, request, datetime.now(timezone.utc) - as_utc(operation.created_at))
        if finding.outcome == HAPPENED:
            pat_num = int(finding.fields["PatNum"])
            await self.operations.settle_from_provider_read(operation, result={"PatNum": pat_num},
                                                            evidence=finding.evidence)
            await self.operations.mark_applied(key)  # committed with the patient row by finalize_into_db
            return pat_num
        if finding.outcome == NOT_DONE:
            await self.operations.settle_from_provider_read(operation, result=None, evidence=finding.evidence)
            return None
        if finding.outcome == WAITING:
            raise OutcomeNotKnownYet(f"An earlier attempt to add this patient timed out. {finding.evidence}")
        raise OutcomeNeedsPerson(f"An earlier attempt to add this patient timed out. {finding.evidence}")

    async def _find_patients(self, last_name: str, birth_date: str, contact_id: str) -> list | None:
        """The dental system's patients with this last name and birth date; None when there are
        more than it can list, so the caller never decides from part of them."""
        try:
            return await self.practice.find_patients(last_name=last_name, birth_date=birth_date) or []
        except IncompleteAnswer:
            return None
        except ProviderBusy:
            raise  # it only asked FumiSync to wait its turn: no failure to log
        except Exception:
            log.error("The dental system failed to search for the patient",
                      extra={"clinic": self.clinic_id, "contact_ref": fingerprint_value(contact_id)})
            raise

    async def resolve_patnum (self, pat: patient_model, contact_id : str ):
        if not contact_id:
            return None
        
        if not pat.FName.strip() or not pat.LName.strip() or not pat.Birthdate:
            raise PatientMatchError("Patient name and date of birth are required for reliable matching")
        try:
            date.fromisoformat(pat.Birthdate)
        except ValueError as exc:
            raise PatientMatchError("Patient date of birth is invalid") from exc

        row = await self.reserve_patient(
            contact_id = contact_id,
            pat = pat 
        )
        if row.pat_num is not None:
            return(row.id, row.pat_num)

        key = f"patient-create:{row.id}"
        added_earlier = await self._confirmed_earlier_create(key)
        if added_earlier is None:
            added_earlier = await self._settle_earlier_create(key, contact_id)
        if added_earlier is not None:
            # The patient that attempt added, under the details it sent. FumiSync does not change
            # a linked patient's details in the dental system, so any correction stays to staff.
            self.added_patient = True
            return await self.finalize_into_db(row, added_earlier)

        # No earlier attempt is pending: match today's details.
        matches = await self._find_patients(pat.LName, pat.Birthdate, contact_id)
        if matches is None:
            raise PatientMatchError(f"{TOO_MANY_PATIENTS}, so the patient cannot be matched safely; "
                                    "manual resolution is required")
        candidates = [match for match in matches if is_same_patient(
            match, first_name=pat.FName, last_name=pat.LName, birth_date=pat.Birthdate)]
        if len(candidates) > 1 or (matches and not candidates):
            raise PatientMatchError("Patient identity is ambiguous; manual resolution is required")
        if candidates:
            return await self.finalize_into_db(row, candidates[0].patient_id)

        async def create():
            # The journal keeps the system's patient id as "PatNum".
            return {"PatNum": await self.practice.create_patient(pat)}
        created = await self.operations.execute(key=key, resource_id=row.id, action="patient_create",
            request=pat.model_dump(mode="json"), call=create)
        await self.operations.mark_applied(key)
        self.added_patient = True
        return await self.finalize_into_db(row, created["PatNum"])
