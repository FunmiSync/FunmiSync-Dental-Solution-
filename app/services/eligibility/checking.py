"""One eligibility check, from the question to a finding the clinic's team can read.

    result = await check(question, today=clinic_today)

- A question that is sure to be rejected is not sent (domain.eligibility.missing): the insurer's
  rejection would still be paid for.
- The insurer is asked once, through the clearinghouse (integrations.eligibility). Its answer is
  read by the core's own rule (domain.eligibility.read), the same through any clearinghouse.
- A failure to get an answer is a finding too, never an error for the caller to guess at: the
  clinic's team is shown "not checked yet" in words that say whose problem it is, and
  Finding.retry says whether asking again by itself can help.

Nothing is stored here, and nothing of the question or the answer is logged: both carry a name,
a date of birth and a member ID. The check's record, its timing and the one-check-per-visit rule
are the caller's.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from app.domain import eligibility
from app.domain.eligibility import Finding, Outcome, Question
from app.domain.errors import CredentialsRejected, IntegrationError, ProviderUnavailable, RequestRefused
from app.domain.operations import RequestNotSent
from app.integrations.eligibility.ports import ANSWER_WITHIN, EligibilitySource, InsurerNotCarried
from app.integrations.eligibility.registry import eligibility_source

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    finding: Finding
    asked: bool = False    # the question may have reached the insurer (its outcome can still be unknown)
    answered: bool = False  # an answer came back and was read (it can still be "not answering now")
    charged: bool = False  # the clearinghouse bills FumiSync for the answer
    reference: str = ""    # the clearinghouse's id for the check, for our team and its support


async def check(question: Question, *, today: date, within: float = ANSWER_WITHIN,
                source: EligibilitySource | None = None) -> CheckResult:
    """Ask whether the patient is covered on the visit's day. today: the clinic's own date.
    source: who is asked; FumiSync's clearinghouse unless a tool or a test names another."""
    stopped = eligibility.missing(question)
    if stopped is not None:
        return CheckResult(stopped)
    source = source or eligibility_source()
    try:
        answer = await source.ask(question, today=today, within=within)
    except RequestNotSent as busy:
        # Nothing left FumiSync: its own limit for open checks, or the clearinghouse was not reached.
        return _unanswered(busy, eligibility.CHECK_DELAYED, retry=True, asked=False)
    except ProviderUnavailable as down:
        # Sent, and no answer came back in time: the clearinghouse may still have asked the insurer.
        return _unanswered(down, eligibility.CHECK_DELAYED, retry=True, asked=True)
    except CredentialsRejected as rejected:
        return _unanswered(rejected, eligibility.NOT_CONNECTED, asked=False)
    except InsurerNotCarried as unknown:
        return _unanswered(unknown, eligibility.INSURER_UNREACHABLE, asked=False)
    except RequestRefused as refused:
        return _unanswered(refused, eligibility.REQUEST_PROBLEM, asked=False)
    except IntegrationError as unread:
        # An answer came and could not be read: the insurer may have been asked, and paid for.
        return _unanswered(unread, eligibility.REQUEST_PROBLEM, asked=True)
    finding = eligibility.read(answer, visit_on=question.visit_on, today=today,
                               for_dependent=question.patient is not None)
    return CheckResult(finding, asked=True, answered=True, charged=source.charged(answer), reference=answer.reference)


def _unanswered(error: Exception, reason: str, *, asked: bool, retry: bool = False) -> CheckResult:
    outcome = Outcome.NO_ANSWER if retry else Outcome.NOT_CHECKED
    # The kind of failure only: a vendor's message is never trusted to be free of patient details.
    log = logger.warning if retry else logger.error
    log("An eligibility check got no answer", extra={"reason": reason, "error_type": type(error).__name__})
    return CheckResult(Finding(outcome, reason, retry=retry), asked=asked)
