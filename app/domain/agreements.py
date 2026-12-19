"""FumiSync's agreements, and the version of each that people accept now (owner, 2026-12-15).

Each person accepts the Terms of Service and the Privacy Policy for themselves. A business accepts
the Business Associate Agreement (BAA) once, signed by one of its admins: a DSO for itself and
every clinic it adds, a standalone clinic for itself. A DSO's clinic is covered by its DSO's.

The text of each document lives in the frontend (src/legal), under the same version. Changing a
document's words means a new version here and there, on the same day: everyone is then asked to
accept the new one the next time they open FumiSync.
"""

TERMS = "terms"
PRIVACY = "privacy"
BAA = "baa"

PERSONAL = (TERMS, PRIVACY)
DOCUMENTS = (TERMS, PRIVACY, BAA)

CURRENT_VERSION = {
    TERMS: "2026-12-15",
    PRIVACY: "2026-12-15",
    BAA: "2026-12-15",
}

TITLE = {
    TERMS: "Terms of Service",
    PRIVACY: "Privacy Policy",
    BAA: "Business Associate Agreement",
}

# The eligibility terms: what a clinic's admin agrees to when they allow FumiSync to check its
# patients' insurance under the clinic's NPI (services.eligibility.settings). Not one of the
# documents above: it is agreed per clinic and per NPI, on the clinic's settings page, and its
# proof is kept apart (eligibility_permissions). Its text lives in the frontend under this version.
ELIGIBILITY_TERMS = "Eligibility terms"
ELIGIBILITY_TERMS_VERSION = "1"

# Who signs a business's BAA (business_type): the DSO, or a clinic that has no DSO.
DSO_BUSINESS = "dso"
CLINIC_BUSINESS = "clinic"


def is_current(document: str, version: str | None) -> bool:
    return CURRENT_VERSION.get(document) == (version or "").strip()
