"""How an outside action recorded in the operation journal can end, whatever the provider.

The journal (app.services.external_operations) writes down each outside action (a
booking, a payment, a transfer) before sending it, so it is never repeated blindly.
These are its outcomes. They belong to no provider: an appointment that needs checking
is not a billing error, and billing maps them to HTTP codes in its own controllers.
"""


class OperationError(Exception):
    """An outside action recorded in the journal could not go ahead."""


class ReconciliationRequired(OperationError):
    """Its outcome is unknown: settle what really happened before doing it again."""


class OutcomeNotKnownYet(ReconciliationRequired):
    """A call that timed out may still show up at the provider; look again shortly."""


class OutcomeNeedsPerson(ReconciliationRequired):
    """The provider's records do not settle what happened; a person must decide."""


class OperationRequestMismatch(OperationError, ValueError):
    """The action's key was already used for a different request."""


class DefinitiveRejection(Exception):
    """The provider certainly did not act (it said no): the journal records it as failed,
    not unknown. Providers raise their own subclass, e.g. ToroForge's."""


class RequestNotSent(Exception):
    """The call failed before the request left our server: our circuit breaker blocked it,
    or no connection could be opened. The provider cannot have acted on it, so the journal
    frees the action and the next attempt sends it straight away. Anything that fails after
    the request may have gone out (a timeout waiting for the answer, a dropped connection, a
    5xx) is not this: its outcome is unknown and is checked before any retry."""


class AlreadyRefused(OperationError, DefinitiveRejection):
    """The provider already refused this exact request; sending it again would be refused
    the same way. A new attempt with different details (another username) is allowed."""
