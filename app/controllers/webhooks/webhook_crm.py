"""CRM webhooks: the CRM's name in the URL picks its adapter, which checks and reads the request.

For GoHighLevel the URL, the X-Webhook-Secret header, the fields and the error codes are
the same as before. The sender is checked before the body is read, so a caller without
the clinic's secret learns nothing about the payload format.
"""
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.integrations.crm.registry import crm_adapter_for
from app.schemas.api import webhook_response
from app.services.crm_webhook_service import (accept_webhook_event, get_webhook_clinic, record_webhook_auth_failure,
                                              secret_accepted, stored_webhook_secret)

router = APIRouter(
    prefix="/webhook",
    tags=["CRM Webhooks"]
)

# Each CRM sends its own JSON; GoHighLevel's fields are those of Webhook_requests.
_ANY_CRM_BODY = {"requestBody": {"required": True, "content": {"application/json": {"schema": {
    "type": "object", "description": "The CRM's own webhook payload, checked by its adapter."}}}}}


@router.post("/{crm_type}/{clinic_id}", status_code=202, response_model=webhook_response, openapi_extra=_ANY_CRM_BODY)
async def webhooks(
    crm_type: str,
    clinic_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    clinic = await get_webhook_clinic(db, clinic_id=clinic_id, crm_type=crm_type)
    adapter = crm_adapter_for(crm_type)
    if adapter is None:
        raise HTTPException(status_code=403, detail="incorrect webhook url")

    body = await request.body()
    stored = stored_webhook_secret(clinic)  # as loaded with the clinic: a rotation since is not this one
    try:
        adapter.check_sender(headers=request.headers, body=body, stored_secret=stored)
    except HTTPException:
        await record_webhook_auth_failure(db, clinic, crm_type=crm_type)
        raise
    await secret_accepted(db, clinic, stored)  # still the current secret: the CRM has it, the team's notice closes

    try:
        events = adapter.read_events(json.loads(body or b"null"))
    except json.JSONDecodeError as exc:
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body", exc.pos), "msg": "JSON decode error",
                                       "input": {}, "ctx": {"error": exc.msg}}]) from exc
    except ValidationError as exc:
        # The same 422 shape FastAPI gives for a body it validates itself.
        raise RequestValidationError([{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]) from exc
    responses = [await accept_webhook_event(db, clinic, crm_type=crm_type, payload=event) for event in events]
    return responses[0]
