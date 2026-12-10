"""GoHighLevel's appointment statuses in the core's words, and back (owner, 2026-12-07).

GoHighLevel: new, confirmed, cancelled, showed, noshow, invalid. The core: Scheduled, Broken,
Complete (app.domain.appointment_status), with NO_SHOW or CANCELLED saying why a Broken one broke.
"""
from app.domain.appointment_status import BROKEN, CANCELLED, COMPLETE, NO_SHOW, SCHEDULED, core_status

_TO_CORE = {
    "new": (SCHEDULED, None),        # booked, not confirmed yet: it is still on the schedule
    "confirmed": (SCHEDULED, None),
    "cancelled": (BROKEN, CANCELLED),
    "noshow": (BROKEN, NO_SHOW),
    "showed": (COMPLETE, None),
}


def to_core(word: str | None) -> tuple[str, str | None]:
    """(status, broken_kind) for GoHighLevel's word.

    A workflow written before FumiSync translated statuses sends the core's own words
    ("Scheduled"): they are kept, in the core's spelling. Any other word ("invalid") is passed
    on as it is, so the dental system refuses it and the clinic is told, as before."""
    text = (word or "").strip()
    known = _TO_CORE.get(text.lower())
    if known is not None:
        return known
    return core_status(text) or text, None


def from_core(status: str, broken_kind: str | None = None) -> str:
    """GoHighLevel's word for the core's status. A Broken appointment is a no-show only when the
    dental system says so; otherwise it is cancelled."""
    if status == SCHEDULED:
        return "confirmed"
    if status == COMPLETE:
        return "showed"
    if status == BROKEN:
        return "noshow" if broken_kind == NO_SHOW else "cancelled"
    raise ValueError(f"GoHighLevel has no status for {status!r}")
