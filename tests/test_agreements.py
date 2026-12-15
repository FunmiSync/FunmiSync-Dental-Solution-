"""FumiSync's agreements (owner, 2026-12-15): every person accepts the Terms of Service and the
Privacy Policy; every business signs the Business Associate Agreement once, through an admin (a
DSO for itself and its clinics, a standalone clinic for itself). Each acceptance is final proof.

The people (test_clinic_team): Tola owns the DSO Bright Smiles; Kemi is the admin of its clinic
Harbour and Sade its staff; Femi owns the standalone clinic Lagoon; Bola is the DSO's staff."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from runtime_support import configure_test_environment
configure_test_environment()

from pydantic import ValidationError
from sqlalchemy import func, select

from test_audit_log import AuditLogTestCase, setUpModule, tearDownModule  # noqa: F401 (the module's guard)
from test_phase_5_services import clinic_payload
from app.controllers.workspaces import workspace as routes
from app.domain import agreements as docs
from app.models.entities import AgreementAcceptance, AuditRowsAreFinal
from app.schemas.api import (accept_agreements_request, agreement_in, baa_for_business_in, baa_signature_in,
                             signup_verify_request)
from app.services import agreements, registration
from app.services.errors import Conflict, InvalidRequest, PermissionDenied
from app.services.workspace_service import build_my_workspaces

NOW = docs.CURRENT_VERSION
OLD = "2020-01-01"
SEEN = agreements.Seen(ip_address="203.0.113.7", user_agent="Test browser")


def own(version=None):
    return [agreement_in(document=docs.TERMS, version=version or NOW[docs.TERMS]),
            agreement_in(document=docs.PRIVACY, version=version or NOW[docs.PRIVACY])]


def baa_for(kind, business_id, *, version=None, title="Owner"):
    return baa_for_business_in(business_type=kind, business_id=business_id, version=version or NOW[docs.BAA],
                               signer_title=title)


class AgreementsTestCase(AuditLogTestCase):
    async def accept(self, user, *, accept=(), baa=()):
        await self.db.refresh(user)  # a refused try before this one rolled back, and expired it
        await routes.accept_agreements(accept_agreements_request(accept=list(accept), baa=list(baa)),
                                       request=SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"),
                                                               headers={"user-agent": "Test browser"}),
                                       current_user=user, db=self.db)

    async def me(self, user) -> dict:
        return await build_my_workspaces(self.db, user=user)

    async def rows(self, **where) -> list[AgreementAcceptance]:
        query = select(AgreementAcceptance).order_by(AgreementAcceptance.accepted_at)
        for name, value in where.items():
            query = query.where(getattr(AgreementAcceptance, name) == value)
        return list((await self.db.scalars(query)).all())

    async def baa_of(self, user, **match):
        """The BAA a person's workspace shows, for the workspace matching scope/ids."""
        for item in (await self.me(user))["workspaces"]:
            if all(getattr(item, name) == value for name, value in match.items()):
                return item.baa
        raise AssertionError(f"No workspace {match}")


class OwnDocumentsTests(AgreementsTestCase):
    async def test_someone_who_never_accepted_is_asked_for_both(self):
        me = await self.me(self.sade)
        self.assertEqual(me["email"], "sade@clinic.example")
        self.assertEqual(me["agreements"]["needed"], [{"document": "terms", "version": NOW["terms"]},
                                                      {"document": "privacy", "version": NOW["privacy"]}])
        self.assertEqual(me["agreements"]["accepted"], [])

    async def test_accepting_both_is_kept_as_proof_and_not_asked_again(self):
        await self.accept(self.sade, accept=own())
        me = await self.me(self.sade)
        self.assertEqual(me["agreements"]["needed"], [])
        self.assertEqual([(item["document"], item["version"]) for item in me["agreements"]["accepted"]],
                         [("terms", NOW["terms"]), ("privacy", NOW["privacy"])])
        rows = await self.rows(user_id=self.sade.id)
        self.assertEqual({(row.document, row.signer_name, row.signer_email, row.ip_address, row.user_agent)
                          for row in rows},
                         {(document, "sade", "sade@clinic.example", "203.0.113.7", "Test browser")
                          for document in ("terms", "privacy")})

    async def test_accepting_again_adds_nothing(self):
        await self.accept(self.sade, accept=own())
        await self.accept(self.sade, accept=own())
        self.assertEqual(len(await self.rows(user_id=self.sade.id)), 2)

    async def test_older_words_are_refused_so_the_screen_reloads(self):
        with self.assertRaises(Conflict):
            await self.accept(self.sade, accept=own(OLD))
        self.assertEqual(await self.rows(user_id=self.sade.id), [])

    async def test_a_new_version_asks_again(self):
        await self.accept(self.sade, accept=own())
        with patch.dict(docs.CURRENT_VERSION, {docs.TERMS: "2027-01-01"}):
            me = await self.me(self.sade)
        self.assertEqual(me["agreements"]["needed"], [{"document": "terms", "version": "2027-01-01"}])

    async def test_something_must_be_accepted(self):
        with self.assertRaises(ValidationError):
            accept_agreements_request()


class SignUpTests(AgreementsTestCase):
    async def test_a_google_sign_up_saves_what_was_ticked_with_the_account(self):
        user = await registration.create_google_user(
            self.db, full_name="Ada Obi", google_user={"sub": "g-1", "email": "ada@example.com", "name": "Ada"},
            agreements=own(), seen=SEEN)
        self.assertEqual({row.document for row in await self.rows(user_id=user.id)}, {"terms", "privacy"})
        self.assertEqual((await self.me(user))["agreements"]["needed"], [])

    async def test_a_sign_up_with_older_words_is_asked_again_in_the_app(self):
        user = await registration.create_google_user(
            self.db, full_name="Ada Obi", google_user={"sub": "g-2", "email": "ada2@example.com", "name": "Ada"},
            agreements=own(OLD), seen=SEEN)
        self.assertEqual(await self.rows(user_id=user.id), [])
        self.assertEqual(len((await self.me(user))["agreements"]["needed"]), 2)

    async def test_the_code_check_carries_what_was_ticked(self):
        request = signup_verify_request(email="ade@example.com", code="123 456", password="secret-pass",
                                        agreements=own())
        self.assertEqual([item.document for item in request.agreements], ["terms", "privacy"])
        # An older app sends nothing: the account is created, and the app asks later.
        self.assertEqual(signup_verify_request(email="ade@example.com", code="123456",
                                               password="secret-pass").agreements, [])

    async def test_only_a_persons_own_documents_go_with_sign_up(self):
        with self.assertRaises(ValidationError):
            agreement_in(document="baa", version=NOW["baa"])


class DsoBaaTests(AgreementsTestCase):
    async def test_the_dso_admin_signs_for_the_dso_and_all_its_clinics(self):
        self.assertEqual((await self.baa_of(self.tola, scope_type="dso")).signed, False)
        self.assertTrue((await self.baa_of(self.tola, scope_type="dso")).can_sign)

        await self.accept(self.tola, baa=[baa_for("dso", self.dso.id, title="  Chief   executive ")])

        for user, match in ((self.tola, {"scope_type": "dso"}), (self.kemi, {"clinic_id": self.harbour.id}),
                            (self.sade, {"clinic_id": self.harbour.id}), (self.bola, {"scope_type": "dso"})):
            baa = await self.baa_of(user, **match)
            self.assertEqual((baa.business_type, baa.business_id, baa.business_name, baa.signed),
                             ("dso", self.dso.id, "Bright Smiles", True), user.full_name)
            self.assertEqual((baa.signed_by_name, baa.signed_by_title, baa.signed_version),
                             ("tola", "Chief executive", NOW["baa"]))
        [row] = await self.rows(document="baa")
        self.assertEqual((row.dso_id, row.clinic_id, row.business_name, row.user_id),
                         (self.dso.id, None, "Bright Smiles", self.tola.id))
        self.assertEqual(self.lines(await self.dso_log()),
                         [("tola", "Signed the Business Associate Agreement for Bright Smiles, as Chief executive")])

    async def test_a_dso_clinics_team_never_signs_for_the_dso(self):
        dso_id, harbour_id = self.dso.id, self.harbour.id  # read before a refusal rolls back
        self.assertFalse((await self.baa_of(self.kemi, clinic_id=harbour_id)).can_sign)
        with self.assertRaises(PermissionDenied):
            await self.accept(self.kemi, baa=[baa_for("dso", dso_id)])
        with self.assertRaises(InvalidRequest):  # the clinic is covered by its DSO's
            await self.accept(self.kemi, baa=[baa_for("clinic", harbour_id)])
        with self.assertRaises(PermissionDenied):  # the DSO's staff
            await self.accept(self.bola, baa=[baa_for("dso", dso_id)])
        self.assertEqual(await self.rows(document="baa"), [])

    async def test_a_second_admin_finds_it_signed_and_adds_nothing(self):
        await self.accept(self.tola, baa=[baa_for("dso", self.dso.id)])
        await self.accept(self.tola, baa=[baa_for("dso", self.dso.id, title="CEO")])
        self.assertEqual(len(await self.rows(document="baa")), 1)

    async def test_a_new_dso_signs_with_its_registration(self):
        ade = await self.user("ade")
        dso = await registration.create_dso(
            self.db, user_id=ade.id, name="Ade Dental Group",
            baa=baa_signature_in(version=NOW["baa"], signer_title="Owner"), seen=SEEN)
        baa = await self.baa_of(ade, scope_type="dso")
        self.assertEqual((baa.business_id, baa.signed, baa.signed_by_name), (dso.id, True, "ade"))
        [row] = await self.rows(dso_id=dso.id)
        self.assertEqual((row.ip_address, row.signer_email), ("203.0.113.7", "ade@clinic.example"))

    async def test_a_new_dso_without_a_signature_is_asked_in_the_app(self):
        # An older app sends none; a page left open sends older words.
        for name, baa in (("ade", None), ("bisi", baa_signature_in(version=OLD, signer_title="Owner"))):
            owner = await self.user(name)
            dso = await registration.create_dso(self.db, user_id=owner.id, name=f"{name} Group", baa=baa)
            with self.subTest(name=name):
                baa_now = await self.baa_of(owner, scope_type="dso")
                self.assertEqual((baa_now.signed, baa_now.can_sign), (False, True))
                self.assertEqual(await self.rows(dso_id=dso.id), [])


class ClinicBaaTests(AgreementsTestCase):
    async def test_a_standalone_clinics_admin_signs_for_it(self):
        baa = await self.baa_of(self.femi, clinic_id=self.lagoon.id)
        self.assertEqual((baa.business_type, baa.can_sign, baa.signed), ("clinic", True, False))
        await self.accept(self.femi, accept=own(), baa=[baa_for("clinic", self.lagoon.id, title="Dentist")])
        baa = await self.baa_of(self.femi, clinic_id=self.lagoon.id)
        self.assertEqual((baa.signed, baa.signed_by_title), (True, "Dentist"))
        self.assertEqual(self.lines(await self.clinic_log(self.lagoon)),
                         [("femi", "Signed the Business Associate Agreement for Lagoon, as Dentist")])
        self.assertEqual((await self.me(self.femi))["agreements"]["needed"], [])

    async def test_someone_outside_the_clinic_cannot_sign_for_it(self):
        with self.assertRaises(PermissionDenied):
            await self.accept(self.sade, baa=[baa_for("clinic", self.lagoon.id)])

    async def test_nothing_is_saved_when_one_business_is_refused(self):
        with self.assertRaises(PermissionDenied):
            await self.accept(self.femi, accept=own(), baa=[baa_for("dso", self.dso.id)])
        self.assertEqual(await self.rows(), [])

    async def test_a_new_standalone_clinic_signs_with_its_registration(self):
        ade = await self.user("ade")
        clinic = await registration.register_standalone_clinic(
            self.db, payload=clinic_payload(clinic_name="Ade Smiles",
                                            baa=baa_signature_in(version=NOW["baa"], signer_title="Owner")),
            owner_id=ade.id, seen=SEEN)
        baa = await self.baa_of(ade, clinic_id=clinic.id)
        self.assertEqual((baa.business_type, baa.signed, baa.signed_by_name), ("clinic", True, "ade"))
        self.assertEqual(self.lines(await self.clinic_log(clinic, user=ade)),
                         [("ade", "Registered the clinic Ade Smiles"),
                          ("ade", "Signed the Business Associate Agreement for Ade Smiles, as Owner")])

    async def test_a_dso_clinic_registered_with_a_signature_leaves_it_to_the_dso(self):
        clinic = await registration.register_dso_clinic(
            self.db, dso=self.dso, actor_user_id=self.kemi.id,
            payload=clinic_payload(clinic_name="Marina", baa=baa_signature_in(version=NOW["baa"], signer_title="Owner")))
        self.assertEqual(await self.rows(clinic_id=clinic.id), [])

    async def test_a_job_title_follows_the_name_rules(self):
        for title in ("A", "x" * 81, "Owner www.example.com", "me@example.com", "<b>Owner</b>"):
            with self.subTest(title=title), self.assertRaises(ValidationError):
                baa_signature_in(version=NOW["baa"], signer_title=title)


class ProofTests(AgreementsTestCase):
    async def test_a_row_can_never_be_changed_or_deleted(self):
        await self.accept(self.sade, accept=own())
        sade_id = self.sade.id
        [row, _] = await self.rows(user_id=sade_id)
        row.version = "1999-01-01"
        with self.assertRaises(AuditRowsAreFinal):
            await self.db.flush()
        await self.db.rollback()
        [row, _] = await self.rows(user_id=sade_id)
        await self.db.delete(row)
        with self.assertRaises(AuditRowsAreFinal):
            await self.db.flush()
        await self.db.rollback()
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(AgreementAcceptance)), 2)


if __name__ == "__main__":
    unittest.main()
