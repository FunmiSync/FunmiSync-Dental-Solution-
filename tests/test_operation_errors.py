"""The operation journal's outcomes belong to the core, and billing still answers as it did.

They used to inherit from ToroForge's errors, and billing's HTTP codes depended on that.
Now they are neutral (app.domain.operations), so billing maps them explicitly; these
tests pin the codes it gave before the change.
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

    def test_billing_keeps_its_http_codes(self):
        expected = {  # area: (reconciliation required, key reused for a different request)
            errors.raise_wallet_http_error: (500, 400),
            # KYC's only journaled step is the new password once KYC is verified: in doubt,
            # the customer is told to check again in a few minutes (2026-12-03).
            errors.raise_kyc_http_error: (503, 400),
            errors.raise_funding_http_error: (502, 400),
            errors.raise_wallet_transfer_http_error: (502, 400),
        }
        for mapper, (reconcile, mismatch) in expected.items():
            with self.subTest(area=mapper.__name__):
                self.assertEqual(status_for(mapper, ReconciliationRequired("needs a check")), reconcile)
                self.assertEqual(status_for(mapper, OperationRequestMismatch(
                    "Idempotency key was used for a different request")), mismatch)


class WalletCodesTests(unittest.TestCase):
    def test_a_refused_request_is_409_and_an_unavailable_toroforge_is_503(self):
        from app.domain.operations import AlreadyRefused
        from app.infrastructure.providers.toroforge.exceptions import ToroForgeNotReachedError, ToroForgeTimeoutError
        for exc, code in ((AlreadyRefused("already refused"), 409), (ToroForgeNotReachedError("down"), 503),
                          (ToroForgeTimeoutError("slow"), 503)):
            with self.subTest(error=type(exc).__name__):
                self.assertEqual(status_for(errors.raise_wallet_http_error, exc), code)



class TransferAnswersTests(unittest.IsolatedAsyncioTestCase):
    """Owner, 2026-12-09: a transfer ToroForge has not confirmed is accepted and being confirmed
    (202); another to the same clinic waits for it (409, saying why)."""

    def test_another_transfer_to_a_clinic_still_confirming_is_409_with_its_reason(self):
        from app.services.billing.wallet_transfer_service import TransferStillConfirming
        reason = "Your 25.00 USD to Harbour is still being confirmed with ToroForge."
        with self.assertRaises(HTTPException) as caught:
            errors.raise_wallet_transfer_http_error(TransferStillConfirming(reason))
        self.assertEqual((caught.exception.status_code, caught.exception.detail), (409, reason))

    async def test_a_pending_transfer_is_202_and_a_completed_one_201(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from uuid import uuid4
        from fastapi import Response
        from app.controllers.billing import toroforge_wallet_transfer as controller
        from app.schemas.api import toroforge_wallet_transfer_request
        for status_name, code in (("pending", 202), ("completed", 201)):
            with self.subTest(status=status_name):
                service = SimpleNamespace(transfer_from_dso_to_clinic=AsyncMock(return_value={"status": status_name}))
                response = Response(status_code=201)  # the route's own code
                with patch.object(controller, "require_dso_manage", AsyncMock()):
                    await controller.transfer_from_dso_to_clinic(
                        uuid4(), uuid4(), toroforge_wallet_transfer_request(amount="25", currency="USD"),
                        SimpleNamespace(state=SimpleNamespace()), response, SimpleNamespace(id=uuid4()), None,
                        "key", service)
                self.assertEqual(response.status_code, code)

if __name__ == "__main__":
    unittest.main()
