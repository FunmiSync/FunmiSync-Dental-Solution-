"""How a call to an outside system (a CRM, a dental system) can fail, in the core's words.

Every integration raises these, usually as its own subclass with its own name
(OpenDentalAuthError is a CredentialsRejected). The core decides what to do from the
kind of failure alone, so it never needs to know which vendor was called:

- ProviderUnavailable: no usable answer (timeout, connection, 408, 429, 5xx). Worth trying
  again later; the system may already have acted on a write.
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


class IntegrationError(Exception):
    """A call to an outside system failed."""


class ProviderUnavailable(IntegrationError, ConnectionError):
    """The system did not give a usable answer."""


class CredentialsRejected(IntegrationError):
    """The system refused the clinic's credentials."""


class RequestRefused(IntegrationError, ValueError):
    """The system answered and refused the request."""


class NotFound(RequestRefused):
    """The system answered that the record asked for does not exist."""


class IncompleteAnswer(IntegrationError):
    """The system answered, but the whole answer could not be read."""


class UnexpectedAnswer(IntegrationError):
    """The system answered with something it does not document."""
