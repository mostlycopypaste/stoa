"""Relay delivery webhooks (issue #96).

Mounted outside ``/api`` so Resend bursts are not charged to the per-IP API
requester budget. The Svix signature is therefore the only abuse barrier: it is
verified against the raw body before any database access, and an unset secret
refuses every request rather than accepting unsigned events.
"""

import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from svix.webhooks import Webhook, WebhookVerificationError

from stoa.config import settings
from stoa.database import get_db
from stoa.services.arrival import apply_delivery_event

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"], include_in_schema=False)


class RelayEvent(BaseModel):
    type: str
    created_at: datetime
    data: dict[str, Any]


@router.post("/resend")
async def receive_resend_event(
    request: Request, db: AsyncSession = Depends(get_db)
) -> dict[str, bool]:
    secret = settings.resend_webhook_secret
    if not secret:
        raise HTTPException(status_code=503, detail="Webhook not configured")

    body = await request.body()
    try:
        Webhook(secret).verify(body, dict(request.headers))
    except WebhookVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature") from None

    try:
        event = RelayEvent.model_validate_json(body)
    except ValidationError:
        raise HTTPException(status_code=400, detail="Invalid payload") from None

    await apply_delivery_event(db, event.type, event.created_at, event.data)
    # Commit before responding: a failed commit after a 200 would never be
    # retried by the relay, silently losing the very evidence this records.
    await db.commit()
    return {"ok": True}
