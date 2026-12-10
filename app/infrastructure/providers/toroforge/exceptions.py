from app.domain.operations import DefinitiveRejection as _DefinitiveRejection
from app.domain.operations import RequestNotSent


class ToroForgeError(Exception):
    pass


class ToroForgeHTTPError(ToroForgeError):
    pass


class ToroForgeTimeoutError(ToroForgeHTTPError):
    pass


class ToroForgeUnavailableError(ToroForgeHTTPError):
    pass


class ToroForgeNotReachedError(ToroForgeUnavailableError, RequestNotSent):
    """Nothing was sent (circuit breaker open, or no connection): ToroForge cannot have acted.
    Billing still sees ToroForgeUnavailableError; the journal sees RequestNotSent."""


class ToroForgeAuthError(ToroForgeError):
    pass


class ToroForgeValidationError(ToroForgeError):
    pass


class ToroForgeDuplicateNameError(ToroForgeValidationError):
    pass


class ToroForgeWalletCreationError(ToroForgeError):
    pass


class DefinitiveRejection(ToroForgeValidationError, _DefinitiveRejection):
    """A well-formed provider response explicitly rejects a write.

    Billing still sees it as a ToroForgeValidationError; the operation journal sees the
    core's DefinitiveRejection and records the action as failed, not unknown."""
