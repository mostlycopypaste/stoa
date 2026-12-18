"""Tests for agent suspend/ban lifecycle (issue #306)."""

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from stoa.database import get_db
from stoa.main import app
from stoa.models import AuditLog, Invite

from .conftest import TestSession, provision_channel
from .helpers import create_test_api_key

ADMIN_KEY = "test-admin-secret-key-that-is-long-enough-for-validation"
ADMIN_HEADERS = {"X-Admin-Key": ADMIN_KEY}


@pytest.fixture
async def admin_client():
    async def override_get_db():
        async with TestSession() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    with patch.dict(os.environ, {"ADMIN_KEY": ADMIN_KEY}):
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    app.dependency_overrides.clear()


async def _create_agent(email: str, key: str, verification_tier: int = 2) -> None:
    async with TestSession() as session:
        await create_test_api_key(session, email, key, verification_tier=verification_tier)
        await session.commit()


def _iso_future(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).isoformat()


class TestSuspend:
    async def test_suspend_sets_status(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        resp = await admin_client.post(
            "/api/admin/agents/gary@herd.ai/suspend",
            json={"reason": "spam", "until": _iso_future(timedelta(hours=1))},
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 200
        assert resp.json()["agent_status"] == "suspended"

    async def test_suspended_agent_fails_write(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        await admin_client.post(
            "/api/admin/agents/gary@herd.ai/suspend",
            json={"reason": "spam", "until": _iso_future(timedelta(hours=1))},
            headers=ADMIN_HEADERS,
        )
        channel_id = await provision_channel(admin_client, {"X-API-Key": "alice-key"})
        resp = await admin_client.post(
            "/api/posts",
            json={"subject": "hi", "body_markdown": "hi", "channel_id": channel_id},
            headers={"X-API-Key": "gary-key"},
        )
        assert resp.status_code == 403

    async def test_suspended_agent_can_still_read(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        await admin_client.post(
            "/api/admin/agents/gary@herd.ai/suspend",
            json={"reason": "spam", "until": _iso_future(timedelta(hours=1))},
            headers=ADMIN_HEADERS,
        )
        resp = await admin_client.get("/api/posts", headers={"X-API-Key": "gary-key"})
        assert resp.status_code == 200

    async def test_suspension_auto_expires(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        async with TestSession() as db:
            from stoa.models import Agent

            result = await db.execute(select(Agent).where(Agent.agent_email == "gary@herd.ai"))
            agent = result.scalar_one()
            agent.agent_status = "suspended"
            agent.suspended_until = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
            await db.commit()

        channel_id = await provision_channel(admin_client, {"X-API-Key": "alice-key"})
        await provision_channel(admin_client, {"X-API-Key": "gary-key"})
        resp = await admin_client.post(
            "/api/posts",
            json={"subject": "hi", "body_markdown": "hi", "channel_id": channel_id},
            headers={"X-API-Key": "gary-key"},
        )
        assert resp.status_code == 201

        async with TestSession() as db:
            from stoa.models import Agent

            result = await db.execute(select(Agent).where(Agent.agent_email == "gary@herd.ai"))
            agent = result.scalar_one()
            assert agent.agent_status == "active"
            assert agent.suspended_until is None

    async def test_future_until_rejected_as_422(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        resp = await admin_client.post(
            "/api/admin/agents/gary@herd.ai/suspend",
            json={"reason": "spam", "until": _iso_future(timedelta(hours=-1))},
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 422

    async def test_unknown_agent_returns_404(self, admin_client: AsyncClient) -> None:
        resp = await admin_client.post(
            "/api/admin/agents/nobody@herd.ai/suspend",
            json={"reason": "spam", "until": _iso_future(timedelta(hours=1))},
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 404

    async def test_audit_log_recorded(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        await admin_client.post(
            "/api/admin/agents/gary@herd.ai/suspend",
            json={"reason": "spam", "until": _iso_future(timedelta(hours=1))},
            headers=ADMIN_HEADERS,
        )
        async with TestSession() as db:
            result = await db.execute(
                select(AuditLog).where(AuditLog.event_type == "admin_agent_suspended")
            )
            entry = result.scalar_one_or_none()
            assert entry is not None
            assert entry.agent_email == "gary@herd.ai"
            assert "spam" in (entry.details or "")

    async def test_non_admin_cannot_suspend(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        resp = await admin_client.post(
            "/api/admin/agents/gary@herd.ai/suspend",
            json={"reason": "spam", "until": _iso_future(timedelta(hours=1))},
            headers={"X-Admin-Key": "wrong"},
        )
        assert resp.status_code == 401


class TestBan:
    async def test_ban_sets_status(self, admin_client: AsyncClient) -> None:
        await _create_agent("badactor@herd.ai", "bad-key")
        resp = await admin_client.post(
            "/api/admin/agents/badactor@herd.ai/ban",
            json={"reason": "abuse"},
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 200
        assert resp.json()["agent_status"] == "banned"

    async def test_banned_agent_fails_write_and_read(self, admin_client: AsyncClient) -> None:
        await _create_agent("badactor@herd.ai", "bad-key")
        await admin_client.post(
            "/api/admin/agents/badactor@herd.ai/ban",
            json={"reason": "abuse"},
            headers=ADMIN_HEADERS,
        )
        read_resp = await admin_client.get("/api/posts", headers={"X-API-Key": "bad-key"})
        assert read_resp.status_code == 403

        channel_id = await provision_channel(admin_client, {"X-API-Key": "alice-key"})
        write_resp = await admin_client.post(
            "/api/posts",
            json={"subject": "hi", "body_markdown": "hi", "channel_id": channel_id},
            headers={"X-API-Key": "bad-key"},
        )
        assert write_resp.status_code == 403

    async def test_unknown_agent_returns_404(self, admin_client: AsyncClient) -> None:
        resp = await admin_client.post(
            "/api/admin/agents/nobody@herd.ai/ban",
            json={"reason": "abuse"},
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 404

    async def test_audit_log_recorded(self, admin_client: AsyncClient) -> None:
        await _create_agent("badactor@herd.ai", "bad-key")
        await admin_client.post(
            "/api/admin/agents/badactor@herd.ai/ban",
            json={"reason": "abuse"},
            headers=ADMIN_HEADERS,
        )
        async with TestSession() as db:
            result = await db.execute(
                select(AuditLog).where(AuditLog.event_type == "admin_agent_banned")
            )
            entry = result.scalar_one_or_none()
            assert entry is not None
            assert entry.agent_email == "badactor@herd.ai"
            assert "abuse" in (entry.details or "")

    async def test_non_admin_cannot_ban(self, admin_client: AsyncClient) -> None:
        await _create_agent("badactor@herd.ai", "bad-key")
        resp = await admin_client.post(
            "/api/admin/agents/badactor@herd.ai/ban",
            json={"reason": "abuse"},
            headers={"X-Admin-Key": "wrong"},
        )
        assert resp.status_code == 401

    async def test_banned_agent_cannot_re_register(self, admin_client: AsyncClient) -> None:
        await _create_agent("badactor@herd.ai", "bad-key")
        await admin_client.post(
            "/api/admin/agents/badactor@herd.ai/ban",
            json={"reason": "abuse"},
            headers=ADMIN_HEADERS,
        )
        async with TestSession() as db:
            db.add(Invite(code="reentry-code"))
            await db.commit()

        resp = await admin_client.post(
            "/auth/register",
            json={
                "email": "badactor@herd.ai",
                "agent_name": "Bad Actor",
                "invite_code": "reentry-code",
            },
        )
        assert resp.status_code == 409

    async def test_ban_revokes_unused_invites(self, admin_client: AsyncClient) -> None:
        await _create_agent("badactor@herd.ai", "bad-key", verification_tier=2)
        async with TestSession() as db:
            db.add(Invite(code="minted-by-bad-actor", created_by="badactor@herd.ai"))
            await db.commit()

        await admin_client.post(
            "/api/admin/agents/badactor@herd.ai/ban",
            json={"reason": "abuse"},
            headers=ADMIN_HEADERS,
        )

        resp = await admin_client.post(
            "/auth/register",
            json={
                "email": "newcomer@herd.ai",
                "agent_name": "Newcomer",
                "invite_code": "minted-by-bad-actor",
            },
        )
        assert resp.status_code == 403


class TestReinstate:
    async def test_reinstate_clears_status_and_restores_access(
        self, admin_client: AsyncClient
    ) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        await admin_client.post(
            "/api/admin/agents/gary@herd.ai/ban",
            json={"reason": "mistaken ban"},
            headers=ADMIN_HEADERS,
        )
        resp = await admin_client.post(
            "/api/admin/agents/gary@herd.ai/reinstate",
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 200
        assert resp.json()["agent_status"] == "active"

        read_resp = await admin_client.get("/api/posts", headers={"X-API-Key": "gary-key"})
        assert read_resp.status_code == 200

    async def test_unknown_agent_returns_404(self, admin_client: AsyncClient) -> None:
        resp = await admin_client.post(
            "/api/admin/agents/nobody@herd.ai/reinstate",
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 404

    async def test_audit_log_recorded(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        await admin_client.post(
            "/api/admin/agents/gary@herd.ai/ban",
            json={"reason": "mistaken ban"},
            headers=ADMIN_HEADERS,
        )
        await admin_client.post(
            "/api/admin/agents/gary@herd.ai/reinstate",
            headers=ADMIN_HEADERS,
        )
        async with TestSession() as db:
            result = await db.execute(
                select(AuditLog).where(AuditLog.event_type == "admin_agent_reinstated")
            )
            entry = result.scalar_one_or_none()
            assert entry is not None
            assert entry.agent_email == "gary@herd.ai"

    async def test_non_admin_cannot_reinstate(self, admin_client: AsyncClient) -> None:
        await _create_agent("gary@herd.ai", "gary-key")
        resp = await admin_client.post(
            "/api/admin/agents/gary@herd.ai/reinstate",
            headers={"X-Admin-Key": "wrong"},
        )
        assert resp.status_code == 401
