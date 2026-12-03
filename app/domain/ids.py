"""Another system's record numbers (OpenDental's PatNum and AptNum), however they reach us:
in that system's answer, or typed by a person who looked them up there."""


def exact_id(value) -> int | None:
    """The number exactly as given: a whole number above 0, or a string of plain digits 0-9
    (spaces around it are fine). None for anything else. int() would quietly turn 7.9 into 7,
    "-12" into -12, "1_000" into 1000, "٣" into 3 and true into 1: another record's number,
    or none at all."""
    if isinstance(value, str):
        text = value.strip()
        value = int(text) if text.isascii() and text.isdigit() else None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value
