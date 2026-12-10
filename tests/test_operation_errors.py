"""The operation journal's outcomes belong to the core, and billing still answers as it did.

They used to inherit from ToroForge's errors, and billing's HTTP codes depended on that.
Now they are neutral (app.domain.operations), so billing maps them explicitly; these
tests pin the codes it gives.
"""
import unittest

from runtime_support import configure_test_environment
configure_test_environment()

from fastapi import HTTPException

from app.controllers.billing import errors
from app.domain.operations import DefinitiveRejection, OperationRequestMismatch, ReconciliationRequired
from app.infrastructure.providers.toroforge.exceptions import (
    DefinitiveRejection as ToroForgeRejection, ToroForgeError, ToroForgeValidationError,
)


def status_for(mapper, exc):
    with unittest.TestCase().assertRaises(HTTPException) as caught:
        mapper(exc)
    return caught.exception.status_code


class NeutralOutcomeTests(unittest.TestCase):
    def test_the_journals_outcomes_are_not_billing_errors(self):
        for outcome in (ReconciliationRequired, OperationRequestMismatch):
            self.assertFalse(issubclass(outcome, ToroForgeError), outcome)

    def test_toroforges_rejection_is_both_a_billing_error_and_a_definitive_rejection(self):
        self.assertTrue(issubclass(ToroForgeRejection, ToroForgeValidationError))
        self.assertTrue(issubclass(ToroForgeRejection, DefinitiveRejection))

    def test_funding_keeps_its_http_codes(self):
        # Funding is the only billing work left that calls ToroForge through the journal.
        self.assertEqual(status_for(errors.raise_funding_http_error, ReconciliationRequired("needs a check")), 502)
        self.assertEqual(status_for(errors.raise_funding_http_error, OperationRequestMismatch(
            "Idempotency key was used for a different request")), 400)


class TransferCodesTests(unittest.TestCase):
    """A transfer is a move in FumiSync's ledger (owner, 2026-12-10): its refusals are its own rules."""

    def test_each_refusal_has_its_code_and_anything_else_is_500(self):
        for exc, code in ((ToroForgeValidationError("Clinic not found"), 404),
                          (ToroForgeValidationError("Clinic does not belong to this DSO"), 404),
                          (ToroForgeValidationError("DSO treasury wallet has insufficient balance"), 409),
                          (ToroForgeValidationError("Clinic wallet is not active"), 400),
                          (RuntimeError("database gone"), 500)):
            with self.subTest(error=str(exc)):
                self.assertEqual(status_for(errors.raise_wallet_transfer_http_error, exc), code)


if __name__ == "__main__":
    unittest.main()
