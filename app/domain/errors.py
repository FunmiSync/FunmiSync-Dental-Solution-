"""How a call to an outside system (a CRM, a dental system) can fail, in the core's words.

Every integration raises these, usually as its own subclass with its own name
(OpenDentalAuthError is a CredentialsRejected). The core decides what to do from the
kind of failure alone, so it never needs to know which vendor was called:

- ProviderUnavailable: no usable answer (timeout, connection, 408, 429, 5xx). Worth trying
  again later; the system may already have acted on a write.
- ProviderBusy: a ProviderUnavailable that is no outage: the system asked FumiSync to slow down
  (429), or FumiSync's own pace for it had no free turn in time. Nothing was sent; wait as long
  as it asked (retry_after), then send again. Only integrations that pace their calls raise it.
- CredentialsRejected: the clinic's keys or token were refused (401, 403). Only the
  clinic can fix it.
- RequestRefused: the system answered and said no (any other 4xx). Sending the same
  request again cannot help.
- NotFound: a RequestRefused saying the record asked for does not exist (404), such as an
  appointment deleted there.
- IncompleteAnswer: the system answered, but not with everything asked for (a list with
  more pages than are read, or pages that repeat). What came must never be taken as the
  whole answer: a chair's day read in part would show a taken slot as free.
- UnexpectedAnswer: the system answered with something it does not document (null instead
  of a list, a record without a field the core reads). Never read as "nothing there": a
  chair would look free, or a patient who exists would be added again. Our team's to look at.
"""
from app.domain.operations import RequestNotSent


class IntegrationError(Exception):
    """A call to an outside system failed."""


class ProviderUnavailable(IntegrationError, ConnectionError):
    """The system did not give a usable answer."""


class ProviderBusy(ProviderUnavailable, RequestNotSent):
    """The system asked FumiSync to slow down, or FumiSync's own pace for it had no free turn:
    nothing was sent. Not an outage. retry_after: the seconds the system asked everyone to wait,
    when it said."""

    def __init__(self, message: str = "", *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class CredentialsRejected(IntegrationError):
    """The system refused the clinic's credentials."""


class RequestRefused(IntegrationError, ValueError):
    """The system answered and refused the request, or the integration refused it before sending
    (a request the system is known not to take). for_clinic: why, in words the clinic's team can
    act on, when the integration knows; None: the core's general advice."""

    def __init__(self, message: str = "", *, for_clinic: str | None = None):
        super().__init__(message)
        self.for_clinic = for_clinic


class NotFound(RequestRefused):
    """The system answered that the record asked for does not exist."""


class IncompleteAnswer(IntegrationError):
    """The system answered, but the whole answer could not be read."""


class UnexpectedAnswer(IntegrationError):
    """The system answered with something it does not document."""
