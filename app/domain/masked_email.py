"""An email shown only as much as its owner needs to recognise it (owner, 2026-12-16): the first
letter and the last two before the @, and the domain. Anyone looking at an open screen does not
read the whole address. The frontend masks it the same way (src/lib/maskedEmail.ts)."""

HIDDEN = "•••••"


def masked_email(email: str | None) -> str:
    value = (email or "").strip()
    at = value.rfind("@")
    if at < 1:
        return HIDDEN if value else ""
    name, domain = value[:at], value[at:]
    end = name[-2:] if len(name) >= 4 else ""
    return f"{name[0]}{HIDDEN}{end}{domain}"
