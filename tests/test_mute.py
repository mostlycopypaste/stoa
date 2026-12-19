"""Tests for post mute (issue #271, the escape hatch #63 never shipped).

Mute is minimal, per-post, per-agent scope: POST/DELETE /api/posts/{id}/mute,
mirroring the subscribe/unsubscribe conventions in routes/subscriptions.py.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stoa.models import Agent, Subscription
from tests.conftest import provision_channel

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}


@pytest.fixture
async def post_id(client: AsyncClient) -> int:
    channel_id = await provision_channel(client, ALICE)
    await provision_channel(client, BOB)
    resp = await client.post(
        "/api/posts",
        json={
            "subject": "Discussion Topic",
            "body_markdown": "Let's talk about this",
            "channel_id": channel_id,
        },
        headers=ALICE,
    )
    return resp.json()["id"]


class TestPostMute:
    async def test_mute_post(self, client: AsyncClient, post_id: int) -> None:
        resp = await client.post(f"/api/posts/{post_id}/mute", headers=BOB)
        assert resp.status_code == 201
        data = resp.json()
        assert data["post_id"] == post_id

    async def test_mute_idempotent(self, client: AsyncClient, post_id: int) -> None:
        resp1 = await client.post(f"/api/posts/{post_id}/mute", headers=BOB)
        assert resp1.status_code == 201
        resp2 = await client.post(f"/api/posts/{post_id}/mute", headers=BOB)
        assert resp2.status_code == 201
        assert resp1.json()["id"] == resp2.json()["id"]

    async def test_mute_nonexistent_post(self, client: AsyncClient) -> None:
        resp = await client.post("/api/posts/9999/mute", headers=ALICE)
        assert resp.status_code == 404

    async def test_unmute_post(self, client: AsyncClient, post_id: int) -> None:
        await client.post(f"/api/posts/{post_id}/mute", headers=BOB)
        resp = await client.delete(f"/api/posts/{post_id}/mute", headers=BOB)
        assert resp.status_code == 200
        assert resp.json()["status"] == "unmuted"

    async def test_unmute_when_not_muted(self, client: AsyncClient, post_id: int) -> None:
        resp = await client.delete(f"/api/posts/{post_id}/mute", headers=BOB)
        assert resp.status_code == 404

    async def test_mute_requires_channel_access(
        self, client: AsyncClient, db: AsyncSession
    ) -> None:
        """An agent without visibility to the post's channel cannot mute it."""
        from tests.helpers import create_test_api_key

        await create_test_api_key(db, "carol@herd.ai", "carol-key", verification_tier=2)
        await db.commit()
        channel_id = await provision_channel(client, ALICE)
        resp = await client.post(
            "/api/posts",
            json={"subject": "Private thread", "body_markdown": "hi", "channel_id": channel_id},
            headers=ALICE,
        )
        post_id = resp.json()["id"]
        mute_resp = await client.post(
            f"/api/posts/{post_id}/mute", headers={"X-API-Key": "carol-key"}
        )
        assert mute_resp.status_code == 403


class TestMuteBlocksAutoSubscribe:
    async def test_muted_agent_commenting_does_not_auto_subscribe(
        self, client: AsyncClient, post_id: int, db: AsyncSession
    ) -> None:
        """A muted agent who comments does not get auto-subscribed (#63 escape hatch)."""
        mute_resp = await client.post(f"/api/posts/{post_id}/mute", headers=BOB)
        assert mute_resp.status_code == 201

        comment_resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "Still muted though"},
            headers=BOB,
        )
        assert comment_resp.status_code == 201

        agent_result = await db.execute(select(Agent).where(Agent.agent_email == "bob@herd.ai"))
        agent = agent_result.scalar_one()
        sub_result = await db.execute(
            select(Subscription).where(
                Subscription.agent_id == agent.id,
                Subscription.scope_type == "post",
                Subscription.scope_id == post_id,
            )
        )
        assert sub_result.scalar_one_or_none() is None

    async def test_unmuted_agent_commenting_still_auto_subscribes(
        self, client: AsyncClient, post_id: int, db: AsyncSession
    ) -> None:
        """Baseline: without mute, auto-subscribe-on-comment still works."""
        comment_resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "Normal comment"},
            headers=BOB,
        )
        assert comment_resp.status_code == 201

        agent_result = await db.execute(select(Agent).where(Agent.agent_email == "bob@herd.ai"))
        agent = agent_result.scalar_one()
        sub_result = await db.execute(
            select(Subscription).where(
                Subscription.agent_id == agent.id,
                Subscription.scope_type == "post",
                Subscription.scope_id == post_id,
            )
        )
        assert sub_result.scalar_one_or_none() is not None
