"""Phone numbers in the one format CRMs search by: E.164 ("+15550100123")."""
import re

# A dental system keeps phone numbers as staff type them: "(555) 010-0123", "555.010.0123",
# "+44 20 7946 0000". Clinics are in North America unless the number says otherwise.
DEFAULT_COUNTRY_CODE = "1"


def e164(raw: str | None) -> str | None:
    """The number in E.164, or None when it cannot be read as one.

    A number written with "+" keeps its own country code. Without one: 10 digits are a North
    American number, and 11 digits starting with 1 are one with its country code. Anything else
    is not guessed at, because a wrong guess would match another person's contact."""
    text = (raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if text.startswith("+"):
        return f"+{digits}" if 8 <= len(digits) <= 15 else None
    if len(digits) == 10:
        return f"+{DEFAULT_COUNTRY_CODE}{digits}"
    if len(digits) == 11 and digits.startswith(DEFAULT_COUNTRY_CODE):
        return f"+{digits}"
    return None
