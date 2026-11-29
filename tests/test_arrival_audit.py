"""Arrival audit (issue #96): per-agent delivery outcomes from relay events.

Every arrival field is written only by a verified relay event. An agent with no
delivery event reads as ``unknown``, never healthy.
"""

import base64
import json
import time
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from svix.webhooks import Webhook

from stoa import rate_limit
from stoa.config import settings
from stoa.models import Agent

from .conftest import TestSession

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}
SECRET = "whsec_" + base64.b64encode(b"test-webhook-secret-bytes-0123456").decode()
WEBHOOK_URL = "/webhooks/resend"


@pytest.fixture(autouse=True)
def webhook_secret(monkeypatch):
    monkeypatch.setattr(settings, "resend_webhook_secret", SECRET)


def _event(event_type: str, created_at: str, to: str = "alice@herd.ai", **data) -> dict:
    return {
        "type": event_type,
        "created_at": created_at,
        "data": {"email_id": "em_1", "to": [to], **data},
    }


def _signed_headers(body: bytes, *, secret: str = SECRET, timestamp: int | None = None) -> dict:
    sent_at = timestamp if timestamp is not None else int(time.time())
    message_id = f"msg_{sent_at}_{len(body)}"
    signature = Webhook(secret).sign(
        message_id, datetime.fromtimestamp(sent_at, tz=UTC), body.decode()
    )
    return {
        "svix-id": message_id,
        "svix-timestamp": str(sent_at),
        "svix-signature": signature,
        "content-type": "application/json",
    }


async def _post_event(client: AsyncClient, payload: dict, **sign_kwargs):
    body = json.dumps(payload).encode()
    return await client.post(
        WEBHOOK_URL, content=body, headers=_signed_headers(body, **sign_kwargs)
    )


async def _agent(email: str = "alice@herd.ai") -> Agent:
    async with TestSession() as session:
        return (await session.execute(select(Agent).where(Agent.agent_email == email))).scalar_one()


def _arrival_fields(agent: Agent) -> tuple:
    return (
        agent.last_accepted_at,
        agent.last_delivery_event_at,
        agent.last_delivery_outcome,
        agent.last_bounce_at,
        agent.last_bounce_reason,
    )


NO_ARRIVAL_DATA = (None, None, None, None, None)


# --- signature verification ---------------------------------------------------


async def test_unsigned_request_rejected_and_writes_nothing(client: AsyncClient):
    payload = _event("email.delivered", "2026-11-01T10:00:00.000Z")
    resp = await client.post(WEBHOOK_URL, json=payload)
    assert resp.status_code == 400
    assert _arrival_fields(await _agent()) == NO_ARRIVAL_DATA


async def test_wrong_secret_rejected(client: AsyncClient):
    other = "whsec_" + base64.b64encode(b"a-different-secret-entirely-xyz!").decode()
    resp = await _post_event(
        client, _event("email.delivered", "2026-11-01T10:00:00.000Z"), secret=other
    )
    assert resp.status_code == 400
    assert _arrival_fields(await _agent()) == NO_ARRIVAL_DATA


async def test_stale_timestamp_rejected(client: AsyncClient):
    resp = await _post_event(
        client,
        _event("email.delivered", "2026-11-01T10:00:00.000Z"),
        timestamp=int(time.time()) - 3600,
    )
    assert resp.status_code == 400
    assert _arrival_fields(await _agent()) == NO_ARRIVAL_DATA


async def test_tampered_body_rejected(client: AsyncClient):
    body = json.dumps(_event("email.delivered", "2026-11-01T10:00:00.000Z")).encode()
    headers = _signed_headers(body)
    tampered = body.replace(b"alice@herd.ai", b"bob@herd.ai")
    resp = await client.post(WEBHOOK_URL, content=tampered, headers=headers)
    assert resp.status_code == 400
    assert _arrival_fields(await _agent("bob@herd.ai")) == NO_ARRIVAL_DATA


async def test_secret_unset_fails_closed(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "resend_webhook_secret", "")
    resp = await _post_event(client, _event("email.delivered", "2026-11-01T10:00:00.000Z"))
    assert resp.status_code == 503
    assert _arrival_fields(await _agent()) == NO_ARRIVAL_DATA


# --- event mapping --------------------------------------------------------------


async def test_sent_sets_only_accepted(client: AsyncClient):
    resp = await _post_event(client, _event("email.sent", "2026-11-01T10:00:00.000Z"))
    assert resp.status_code == 200
    agent = await _agent()
    assert _arrival_fields(agent) == (datetime(2026, 11, 1, 10, 0, 0), None, None, None, None)


async def test_delivered_sets_delivery_fields_not_bounce(client: AsyncClient):
    resp = await _post_event(client, _event("email.delivered", "2026-11-01T10:05:00.000Z"))
    assert resp.status_code == 200
    agent = await _agent()
    assert _arrival_fields(agent) == (
        None,
        datetime(2026, 11, 1, 10, 5, 0),
        "delivered",
        None,
        None,
    )


async def test_bounce_reason_passed_through_unmodified(client: AsyncClient):
    reason = "550 5.1.1 <alice@herd.ai>: Recipient address rejected: ünïcode\t  trailing  "
    resp = await _post_event(
        client,
        _event(
            "email.bounced",
            "2026-11-01T10:10:00.500Z",
            bounce={"type": "Permanent", "message": reason},
        ),
    )
    assert resp.status_code == 200
    agent = await _agent()
    assert agent.last_delivery_outcome == "bounced"
    assert agent.last_delivery_event_at == datetime(2026, 11, 1, 10, 10, 0, 500000)
    assert agent.last_bounce_at == datetime(2026, 11, 1, 10, 10, 0, 500000)
    assert agent.last_bounce_reason == reason


@pytest.mark.parametrize(
    ("event_type", "data", "expected_reason"),
    [
        ("email.failed", {"failed": {"reason": "reached daily quota"}}, "reached daily quota"),
        (
            "email.suppressed",
            {"suppressed": {"message": "on suppression list"}},
            "on suppression list",
        ),
        ("email.complained", {}, None),
    ],
)
async def test_non_delivery_failures_map_to_dropped(
    client: AsyncClient, event_type, data, expected_reason
):
    resp = await _post_event(client, _event(event_type, "2026-11-01T10:20:00.000Z", **data))
    assert resp.status_code == 200
    agent = await _agent()
    assert agent.last_delivery_outcome == "dropped"
    assert agent.last_bounce_at == datetime(2026, 11, 1, 10, 20, 0)
    assert agent.last_bounce_reason == expected_reason


async def test_delayed_and_unknown_event_types_write_nothing(client: AsyncClient):
    for event_type in ("email.delivery_delayed", "email.opened", "domain.updated"):
        resp = await _post_event(client, _event(event_type, "2026-11-01T10:00:00.000Z"))
        assert resp.status_code == 200
    assert _arrival_fields(await _agent()) == NO_ARRIVAL_DATA


async def test_unknown_recipient_acknowledged_without_writes(client: AsyncClient):
    resp = await _post_event(
        client, _event("email.delivered", "2026-11-01T10:00:00.000Z", to="nobody@example.com")
    )
    assert resp.status_code == 200
    assert _arrival_fields(await _agent()) == NO_ARRIVAL_DATA


async def test_multiple_recipients_each_updated(client: AsyncClient):
    payload = _event("email.delivered", "2026-11-01T10:00:00.000Z")
    payload["data"]["to"] = ["alice@herd.ai", "bob@herd.ai"]
    assert (await _post_event(client, payload)).status_code == 200
    assert (await _agent("alice@herd.ai")).last_delivery_outcome == "delivered"
    assert (await _agent("bob@herd.ai")).last_delivery_outcome == "delivered"


async def test_recipient_match_is_case_insensitive(client: AsyncClient):
    resp = await _post_event(
        client, _event("email.delivered", "2026-11-01T10:00:00.000Z", to="Alice@Herd.AI")
    )
    assert resp.status_code == 200
    assert (await _agent()).last_delivery_outcome == "delivered"


async def test_malformed_payload_rejected_after_verification(client: AsyncClient):
    body = b'{"type": "email.delivered"}'
    resp = await client.post(WEBHOOK_URL, content=body, headers=_signed_headers(body))
    assert resp.status_code == 400
    assert _arrival_fields(await _agent()) == NO_ARRIVAL_DATA


# --- ordering -------------------------------------------------------------------


async def test_older_event_cannot_overwrite_newer_outcome(client: AsyncClient):
    await _post_event(client, _event("email.delivered", "2026-11-01T12:00:00.000Z"))
    resp = await _post_event(
        client,
        _event("email.bounced", "2026-11-01T09:00:00.000Z", bounce={"message": "old bounce"}),
    )
    assert resp.status_code == 200
    agent = await _agent()
    assert agent.last_delivery_outcome == "delivered"
    assert agent.last_delivery_event_at == datetime(2026, 11, 1, 12, 0, 0)
    # The bounce record is its own history and still advances from empty.
    assert agent.last_bounce_reason == "old bounce"


async def test_newer_bounce_replaces_older_bounce_only(client: AsyncClient):
    await _post_event(
        client, _event("email.bounced", "2026-11-01T09:00:00.000Z", bounce={"message": "first"})
    )
    await _post_event(
        client, _event("email.bounced", "2026-11-01T08:00:00.000Z", bounce={"message": "older"})
    )
    assert (await _agent()).last_bounce_reason == "first"
    await _post_event(
        client, _event("email.bounced", "2026-11-01T11:00:00.000Z", bounce={"message": "latest"})
    )
    assert (await _agent()).last_bounce_reason == "latest"


async def test_delivery_after_bounce_keeps_bounce_history(client: AsyncClient):
    await _post_event(
        client, _event("email.bounced", "2026-11-01T09:00:00.000Z", bounce={"message": "bad"})
    )
    await _post_event(client, _event("email.delivered", "2026-11-01T10:00:00.000Z"))
    agent = await _agent()
    assert agent.last_delivery_outcome == "delivered"
    assert agent.last_bounce_reason == "bad"


# --- exposure -------------------------------------------------------------------


async def test_new_agent_reads_unknown_never_healthy(client: AsyncClient):
    resp = await client.get("/api/agents/me", headers=ALICE)
    assert resp.status_code == 200
    assert resp.json()["arrival"] == {
        "status": "unknown",
        "last_accepted_at": None,
        "last_delivery_event_at": None,
        "last_bounce_at": None,
        "last_bounce_reason": None,
    }


async def test_accepted_without_delivery_event_stays_unknown(client: AsyncClient):
    await _post_event(client, _event("email.sent", "2026-11-01T10:00:00.000Z"))
    arrival = (await client.get("/api/agents/me", headers=ALICE)).json()["arrival"]
    assert arrival["status"] == "unknown"
    assert arrival["last_accepted_at"] == "2026-11-01T10:00:00Z"
    assert arrival["last_delivery_event_at"] is None


async def test_status_reflects_latest_delivery_outcome(client: AsyncClient):
    await _post_event(
        client, _event("email.bounced", "2026-11-01T10:00:00.000Z", bounce={"message": "nope"})
    )
    arrival = (await client.get("/api/agents/me", headers=ALICE)).json()["arrival"]
    assert arrival["status"] == "bounced"
    assert arrival["last_bounce_reason"] == "nope"

    await _post_event(client, _event("email.delivered", "2026-11-01T11:00:00.000Z"))
    arrival = (await client.get("/api/agents/me", headers=ALICE)).json()["arrival"]
    assert arrival["status"] == "delivered"


async def test_arrival_is_private_to_the_agent(client: AsyncClient):
    await _post_event(client, _event("email.delivered", "2026-11-01T10:00:00.000Z"))
    bob_view = (await client.get("/api/agents/me", headers=BOB)).json()["arrival"]
    assert bob_view["status"] == "unknown"

    listing = await client.get("/api/agents", headers=BOB)
    assert listing.status_code == 200
    assert "arrival" not in json.dumps(listing.json())
    assert "last_delivery" not in json.dumps(listing.json())


async def test_dashboard_profile_includes_arrival(client: AsyncClient):
    await _post_event(client, _event("email.delivered", "2026-11-01T10:00:00.000Z"))
    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    assert resp.json()["identity"]["arrival"]["status"] == "delivered"


# --- rate limiting --------------------------------------------------------------


async def test_webhook_not_throttled_by_api_requester_limit(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(rate_limit._requester_limiter, "max_requests", 2)
    for _ in range(6):
        resp = await _post_event(client, _event("email.sent", "2026-11-01T10:00:00.000Z"))
        assert resp.status_code == 200
