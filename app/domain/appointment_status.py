"""An appointment's status in the core's words, whichever CRM and dental system a clinic uses.

The words are OpenDental's own, because they are what CRM workflows sent before FumiSync
translated statuses: appointment rows and chair maps saved with them still match. Each adapter
translates its system's words to and from these (GoHighLevel's "confirmed" is SCHEDULED, its
"noshow" and "cancelled" are BROKEN, and so on).
"""

SCHEDULED = "Scheduled"
BROKEN = "Broken"
COMPLETE = "Complete"

STATUSES = (SCHEDULED, BROKEN, COMPLETE)

# Why a BROKEN appointment was broken, when the dental system says. OpenDental marks both as
# Broken and tells them apart only by the procedure it charts (D9986 missed, D9987 cancelled).
NO_SHOW = "no_show"
CANCELLED = "cancelled"

# Where a visit was first booked (appointments.booked_by), for the dashboard: in the CRM (the
# clinic's marketing) or in the dental system (its front desk). A visit both systems already had
# before the clinic's first load is neither: who booked it is not known (None).
BOOKED_IN_CRM = "crm"
BOOKED_IN_PRACTICE = "practice"


def core_status(word: str | None) -> str | None:
    """One of STATUSES written in any case ("scheduled", "BROKEN"), as the core writes it; None
    for any other word."""
    text = (word or "").strip().lower()
    return next((status for status in STATUSES if status.lower() == text), None)
