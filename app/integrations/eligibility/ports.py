"""What the core needs from an eligibility clearinghouse, in the core's words.

A clearinghouse carries FumiSync's question to the patient's insurer and brings the answer back.
Its adapter turns a Question (app.domain.eligibility) into its vendor's request, and the vendor's
reply into an InsurerAnswer: coverage lines, dates and rejections in the insurers' own standard
terms, which are the same through any clearinghouse. What the answer means is the core's to
decide (app.domain.eligibility.read), never the adapter's.

Failures are raised as the shared kinds in app.domain.errors:
- ProviderUnavailable (and ProviderBusy): no usable answer this time; worth asking again.
- CredentialsRejected: FumiSync's own key was refused, or is not set.
- RequestRefused: the clearinghouse refused the question before any insurer saw it.
- InsurerNotCarried: a RequestRefused saying the clearinghouse cannot take the question to the
  insurer named: FumiSync's id for the insurer is wrong, or the clearinghouse does not carry it.
- UnexpectedAnswer: a reply the adapter cannot read. Never read as "not covered".

An insurer's own rejection is not a failure: it comes back in the answer (InsurerAnswer.rejections).

A clearinghouse also keeps the list of insurers it reaches (PayerDirectory): a question names its
insurer by the clearinghouse's id, which a clinic's dental system does not hold
(app.domain.insurers decides which insurer a clinic's carrier is).
"""
from datetime import date
from typing import Protocol, runtime_checkable

from app.domain.eligibility import InsurerAnswer, Question
from app.domain.errors import RequestRefused
from app.domain.insurers import Payer

# Seconds to wait for one answer. Insurers may take a minute, and the clearinghouse keeps the
# question open for two while it asks them again itself; giving up sooner and asking again
# would leave two questions running for one answer.
ANSWER_WITHIN = 125.0


class InsurerNotCarried(RequestRefused):
    """The clearinghouse cannot take the question to the insurer named."""


@runtime_checkable
class EligibilitySource(Protocol):
    name: str

    async def ask(self, question: Question, *, today: date, within: float = ANSWER_WITHIN) -> InsurerAnswer:
        """Ask the insurer once. today: the clinic's own date, which decides whether the
        visit's day can be named in the question (app.domain.eligibility.date_to_ask_about)."""
        ...

    def charged(self, answer: InsurerAnswer) -> bool:
        """Whether the clearinghouse bills FumiSync for this answer."""
        ...


@runtime_checkable
class PayerDirectory(Protocol):
    name: str

    async def find_payers(self, query: str, *, waiting: bool = False) -> list[Payer]:
        """The insurers nearest to an id or a name, nearest first: dental ones, whether or not
        the clearinghouse can carry checks to them (Payer.checks says). The search is loose, so
        what comes back is something to choose from, never an answer by itself. [] for an empty
        query. waiting: a person is waiting on a page, so it is tried once, briefly."""
        ...
