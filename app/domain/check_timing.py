"""When a visit's eligibility check is asked, and how often (owner, 2026-12-15 and 2026-12-17).

One paid check per visit, never two, asked as near to the visit as the front desk can still act
on its answer:

- A visit booked more than 2 days ahead is checked once, on the last working day before it, at
  the clinic's check hour: a Monday visit on Friday morning. An insurer answers for today, not
  for a day months away, so an answer taken at booking would say little by the visit.
- A visit booked 2 days or less ahead is checked as soon as it is booked. That is its check.
- An answer about the same person from the last 2 days counts as the visit's check (a Quick check
  before they booked): no second question, no second charge.
- An insurer that does not answer is asked again by itself, sooner at first, for 8 hours or until
  the visit starts. It is never shown as a problem with the patient. A try that comes up after
  that (the worker was down meanwhile) is not made: nobody is asked too late.

Extra paid checks happen only when a person asks (Check again after a fix) or the visit moves to
another day.

Everything here is on the clinic's own calendar and wall clock: no timezone is known to this
module. Working days are Monday to Friday. FumiSync keeps no holiday calendar: a check that falls
on a holiday still runs, and the front desk sees it when they are back.
"""
from datetime import date, datetime, time, timedelta

from app.domain.eligibility import Person, Question

AHEAD = 2                           # days: a visit booked this near is checked at booking
COUNTS_FOR = timedelta(days=AHEAD)  # an answer this recent about the same person is the visit's check
CHECK_HOURS = (6, 7, 8)             # what a clinic may choose: before its front desk opens
CHECK_HOUR = 7
SATURDAY = 5
# How long to wait before asking an insurer again, by how many times it has been asked.
RETRY_AFTER = (timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=5), timedelta(minutes=15),
               timedelta(minutes=30))
RETRY_FOR = timedelta(hours=8)


def last_working_day_before(day: date) -> date:
    """The Monday-to-Friday day before this one: Friday, for a Saturday, a Sunday or a Monday."""
    before = day - timedelta(days=1)
    while before.weekday() >= SATURDAY:
        before -= timedelta(days=1)
    return before


def due(visit_on: date, booked: datetime | None, *, check_hour: int = CHECK_HOUR) -> datetime:
    """From when a visit's one check may be asked. booked: when the visit was booked; None when
    nobody knows (it was in both systems before FumiSync was), which is taken as long ago. A
    moment already past means now: a visit for Monday booked on Friday afternoon is due at once."""
    if booked is not None and (visit_on - booked.date()).days <= AHEAD:
        return booked
    return datetime.combine(last_working_day_before(visit_on), time(check_hour))


def counts(answered: datetime, now: datetime) -> bool:
    """Whether an answer about the same person is recent enough to be the visit's check."""
    return timedelta(0) <= now - answered <= COUNTS_FOR


def same_question(question: Question) -> str:
    """What makes two questions the same one: the insurer, the clinic it is asked for, the member
    ID, and who is asked about, exactly as they are sent, capitals and spaces around them aside.
    Nothing else is read as alike: a member ID or a name a person has just corrected is another
    question, and must be asked. The visit's day is no part of it: an answer says from when to
    when the plan runs, and is read again for the other day (domain.eligibility.on_day). The
    caller keeps only a keyed hash of this, never the text itself."""
    people = [question.policyholder, question.patient] if question.patient is not None else [question.policyholder]
    return "\n".join([_sent(question.payer_id), _sent(question.npi), _sent(question.member_id),
                      *(_person(person) for person in people), question.relationship or ""])


def _person(person: Person) -> str:
    born = person.birth_date.isoformat() if person.birth_date is not None else ""
    return f"{_sent(person.first_name)}|{_sent(person.last_name)}|{born}"


def _sent(text: str) -> str:
    return " ".join(text.split()).casefold()


def retry_at(asked: int, *, first_asked: datetime, now: datetime, visit_starts: datetime | None) -> datetime | None:
    """When to ask again an insurer that did not answer; None to stop asking. asked: how many
    times it has been asked. It stops when the next try would fall after RETRY_FOR from the first
    one, or once the visit has started: the patient is in the chair."""
    again = now + RETRY_AFTER[min(max(asked, 1), len(RETRY_AFTER)) - 1]
    if again > first_asked + RETRY_FOR or (visit_starts is not None and again >= visit_starts):
        return None
    return again


def too_late(asked: int, *, first_asked: datetime, now: datetime, visit_starts: datetime | None) -> bool:
    """Whether a try that was put off comes up too late to be made. asked: how many times the
    check has been taken, this time included; the first try is never too late here. retry_at
    only ever puts a try inside RETRY_FOR and before the visit starts, but the worker that makes
    it may have been down since: by the time it is back, the insurer would be asked, and paid,
    for an answer nobody can act on."""
    if asked <= 1:
        return False
    return now > first_asked + RETRY_FOR or (visit_starts is not None and now >= visit_starts)
