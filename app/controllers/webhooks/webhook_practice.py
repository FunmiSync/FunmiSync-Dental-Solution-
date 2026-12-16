"""The dental system's webhook: its changes, for the clinic's CRM (OpenDental -> GoHighLevel).

POST /webhook/practice/<dental system>/<clinic id>. The dental system's name picks its reader
(practice registry), which checks the sender (OpenDental: the clinic's customer key in the
Authorization header) before the body is read, and reads its rows. A 2xx answer tells the dental
system the batch was taken; anything else and it sends the batch again.

POST /webhook/practice/<dental system>/dso/<dso id>: the same, for a DSO whose clinics share one
database (services.shared_practice_changes). Declared first: its address would otherwise be read
as a clinic's with a word added.

POST /webhook/practice/nexhealth: NexHealth's one address for every practice it reaches (Dentrix,
Eaglesoft, Dentrix Enterprise): each message names its practice and is checked by its signature
(services.installed_webhooks). Clinics never see this address: our team registers it with NexHealth.
"""
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database import get_db
from app.integrations.practice.registry import practice_events_for
from app.schemas.api import installed_webhook_response, practice_webhook_response, shared_practice_webhook_response
from app.services import installed_webhooks
from app.services.practice_webhook_service import (
    accept_practice_changes, accept_shared_practice_changes, check_practice_sender, check_shared_practice_sender,
    get_practice_webhook_clinic, get_shared_practice_feed,
)

router = APIRouter(
    prefix="/webhook/practice",
    tags=["Dental System Webhooks"]
)

# Each dental system sends its own JSON (OpenDental: a list of changed rows).
_ANY_PRACTICE_BODY = {"requestBody": {"required": True, "content": {"application/json": {"schema": {
    "description": "The dental system's own webhook payload, read by its adapter."}}}}}


def _reader(emr_type: str):
    reader = practice_events_for(emr_type)
    if reader is None:
        raise HTTPException(status_code=403, detail="incorrect webhook url")
    return reader


async def _events(request: Request, reader) -> list[dict]:
    """The rows sent, read once the sender is known."""
    body = await request.body()
    try:
        payload = json.loads(body or b"null")
    except json.JSONDecodeError as exc:
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body", exc.pos), "msg": "JSON decode error",
                                       "input": {}, "ctx": {"error": exc.msg}}]) from exc
    return reader.read_events(headers=request.headers, body=payload)


@router.post("/nexhealth", status_code=200, response_model=installed_webhook_response,
             openapi_extra=_ANY_PRACTICE_BODY)
async def installed_practice_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    outcome = await installed_webhooks.take(db, body=await request.body(), headers=request.headers)
    return {"outcome": outcome}


@router.post("/{emr_type}/dso/{dso_id}", status_code=200, response_model=shared_practice_webhook_response,
             openapi_extra=_ANY_PRACTICE_BODY)
async def shared_practice_webhook(
    emr_type: str,
    dso_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    feed = await get_shared_practice_feed(db, dso_id=dso_id, provider=emr_type)
    reader = _reader(emr_type)
    await check_shared_practice_sender(db, feed, reader, request.headers)
    events = await _events(request, reader)
    return await accept_shared_practice_changes(db, feed, events=events, reader=reader)


@router.post("/{emr_type}/dso/{dso_id}/{suffix:path}", status_code=200,
             response_model=shared_practice_webhook_response, include_in_schema=False)
async def shared_practice_webhook_with_suffix(
    emr_type: str,
    dso_id: UUID,
    suffix: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """The same webhook, with a word added (see practice_webhook_with_suffix)."""
    return await shared_practice_webhook(emr_type, dso_id, request, db)


@router.post("/{emr_type}/{clinic_id}", status_code=200, response_model=practice_webhook_response,
             openapi_extra=_ANY_PRACTICE_BODY)
async def practice_webhook(
    emr_type: str,
    clinic_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    clinic = await get_practice_webhook_clinic(db, clinic_id=clinic_id, provider=emr_type)
    reader = _reader(emr_type)
    check_practice_sender(clinic, reader, request.headers)
    events = await _events(request, reader)
    return await accept_practice_changes(db, clinic, events=events, reader=reader)


@router.post("/{emr_type}/{clinic_id}/{suffix:path}", status_code=200, response_model=practice_webhook_response,
             include_in_schema=False)
async def practice_webhook_with_suffix(
    emr_type: str,
    clinic_id: UUID,
    suffix: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """The same webhook. OpenDental's own example posts to a subscription's URL with a word added
    (".../appointmentevent"); its documentation does not say whether it adds one."""
    return await practice_webhook(emr_type, clinic_id, request, db)
