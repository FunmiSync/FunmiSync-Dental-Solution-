"""Map billing failures to HTTP errors: funding (ToroForge's answers) and transfers (ledger rules).
Opening a wallet raises the shared service errors (app.services.errors), mapped app-wide."""
from typing import NoReturn

from fastapi import HTTPException, status

from app.domain.operations import OperationError, OperationRequestMismatch
from app.infrastructure.providers.toroforge.exceptions import (
    ToroForgeAuthError,
    ToroForgeError,
    ToroForgeHTTPError,
    ToroForgeTimeoutError,
    ToroForgeUnavailableError,
    ToroForgeValidationError,
)


def _http(status_code: int, detail: str, exc: Exception) -> NoReturn:
    raise HTTPException(status_code=status_code, detail=detail) from exc


def raise_funding_http_error(exc: Exception) -> NoReturn:
    message = str(exc).strip()
    lowered = message.lower()

    if isinstance(exc, (ToroForgeValidationError, OperationRequestMismatch)):
        if "not found" in lowered:
            _http(status.HTTP_404_NOT_FOUND, message or "Funding resource not found", exc)
        if "already" in lowered or "posted successfully" in lowered:
            _http(status.HTTP_409_CONFLICT, message or "Funding request conflicts with existing state", exc)
        _http(status.HTTP_400_BAD_REQUEST, message or "Invalid ToroForge funding request", exc)

    if isinstance(exc, ToroForgeAuthError):
        _http(status.HTTP_502_BAD_GATEWAY, "ToroForge funding provider authentication failed", exc)

    if isinstance(exc, (ToroForgeTimeoutError, ToroForgeUnavailableError)):
        _http(status.HTTP_503_SERVICE_UNAVAILABLE, "ToroForge funding provider is temporarily unavailable", exc)

    # OperationError: e.g. a funding start whose outcome must be reconciled first.
    if isinstance(exc, (ToroForgeHTTPError, ToroForgeError, OperationError)):
        _http(status.HTTP_502_BAD_GATEWAY, message or "ToroForge funding provider error", exc)

    _http(status.HTTP_500_INTERNAL_SERVER_ERROR, "Unexpected error while processing ToroForge funding", exc)


def raise_wallet_transfer_http_error(exc: Exception) -> NoReturn:
    """A transfer is a move in FumiSync's ledger: refusals are the rules it checks, nothing else."""
    message = str(exc).strip()
    lowered = message.lower()

    if isinstance(exc, ToroForgeValidationError):
        if "not found" in lowered or "does not belong" in lowered:
            _http(status.HTTP_404_NOT_FOUND, message or "Wallet transfer resource not found", exc)
        if "insufficient" in lowered:
            _http(status.HTTP_409_CONFLICT, message or "Insufficient wallet balance", exc)
        _http(status.HTTP_400_BAD_REQUEST, message or "Invalid wallet transfer request", exc)

    _http(status.HTTP_500_INTERNAL_SERVER_ERROR, "Unexpected error while processing wallet transfer", exc)
