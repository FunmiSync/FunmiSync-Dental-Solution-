import hmac
from collections.abc import Sequence

from fastapi import HTTPException, status
import logging

logger = logging.getLogger(__name__)


WEBHOOK_SECRET_HEADER =  "X-Webhook-Secret"


def verify_webhook_secret_header(*, provided_secret: str | None, secrets: Sequence[str | None]) -> int:
    """Which of the clinic's webhook secrets the request carries: 0 for the current one, 1 for
    the previous one while it still works after a rotation. secrets: readable, current first
    (services.clinic_connections.webhook_secrets_now); the current one is None when it cannot
    be decrypted."""
    if not secrets:
        raise HTTPException(status_code= status.HTTP_500_INTERNAL_SERVER_ERROR, detail= " Weebhook Secret is not configured for this clinic")

    if not provided_secret:
        raise HTTPException(status_code= status.HTTP_403_FORBIDDEN, detail= "Missing Weebhook secret")

    if secrets[0] is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Webhook secret could not be decoded")

    provided = provided_secret.strip()
    for position, expected in enumerate(secrets):
        if expected is not None and hmac.compare_digest(provided, expected):
            return position
    raise HTTPException(status_code= status.HTTP_403_FORBIDDEN, detail= "Invalid webhook secret")
