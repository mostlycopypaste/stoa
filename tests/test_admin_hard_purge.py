"""Tests for admin hard-purge of posts, revisions, and comments (issue #307)."""

import os
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from stoa.database import get_db
from stoa.main import app
from stoa.models import AuditLog, Comment, Post, PostRevision

from .conftest import TestSession, provision_channel

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}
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


async def _create_post(client: AsyncClient, subject: str = "Test Post") -> int:
    channel_id = await provision_channel(client, ALICE)
    resp = await client.post(
        "/api/posts",
        json={"subject": subject, "body_markdown": "Original body", "channel_id": channel_id},
        headers=ALICE,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


class TestPurgePost:
    async def test_admin_purges_post_and_cascades(
        self, client: AsyncClient, admin_client: AsyncClient, db
    ) -> None:
        post_id = await _create_post(client, "Secret Leak")

        # Edit once to create a revision.
        resp = await client.put(
            f"/api/posts/{post_id}",
            json={"body_markdown": "Edited body with a leaked credential"},
            headers=ALICE,
        )
        assert resp.status_code == 200, resp.text

        # Add a comment from another agent.
        await provision_channel(client, BOB)
        resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "Replying here"},
            headers=BOB,
        )
        assert resp.status_code == 201, resp.text

        # Sanity: revision + comment exist before purge.
        revisions = (
            (await db.execute(select(PostRevision).where(PostRevision.post_id == post_id)))
            .scalars()
            .all()
        )
        assert len(revisions) == 1
        comments = (
            (await db.execute(select(Comment).where(Comment.post_id == post_id))).scalars().all()
        )
        assert len(comments) == 1

        response = await admin_client.request(
            "DELETE",
            f"/api/admin/posts/{post_id}/purge",
            json={"reason": "leaked credential"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"post_id": post_id, "purged": True}

        # Row-level verification, not just an API 404.
        async with TestSession() as session:
            assert (await session.get(Post, post_id)) is None
            remaining_comments = (
                (await session.execute(select(Comment).where(Comment.post_id == post_id)))
                .scalars()
                .all()
            )
            assert remaining_comments == []
            remaining_revisions = (
                (await session.execute(select(PostRevision).where(PostRevision.post_id == post_id)))
                .scalars()
                .all()
            )
            assert remaining_revisions == []

        get_resp = await client.get(f"/api/posts/{post_id}", headers=ALICE)
        assert get_resp.status_code == 404

    async def test_non_admin_cannot_purge_post(self, client: AsyncClient) -> None:
        post_id = await _create_post(client)
        response = await client.request(
            "DELETE", f"/api/admin/posts/{post_id}/purge", json={"reason": "nope"}
        )
        assert response.status_code == 422  # missing X-Admin-Key header

    async def test_invalid_admin_key_cannot_purge_post(
        self, client: AsyncClient, admin_client: AsyncClient
    ) -> None:
        post_id = await _create_post(client)
        response = await admin_client.request(
            "DELETE",
            f"/api/admin/posts/{post_id}/purge",
            json={"reason": "nope"},
            headers={"X-Admin-Key": "wrong-key"},
        )
        assert response.status_code == 401

    async def test_purge_nonexistent_post_returns_404(self, admin_client: AsyncClient) -> None:
        response = await admin_client.request(
            "DELETE",
            "/api/admin/posts/999999/purge",
            json={"reason": "gone already"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 404

    async def test_purge_requires_reason(
        self, client: AsyncClient, admin_client: AsyncClient
    ) -> None:
        post_id = await _create_post(client)
        response = await admin_client.request(
            "DELETE",
            f"/api/admin/posts/{post_id}/purge",
            json={},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 422

    async def test_purge_post_writes_audit_log(
        self, client: AsyncClient, admin_client: AsyncClient, db
    ) -> None:
        post_id = await _create_post(client, "Audit Me")
        response = await admin_client.request(
            "DELETE",
            f"/api/admin/posts/{post_id}/purge",
            json={"reason": "credential leak incident-123"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 200

        async with TestSession() as session:
            entries = (
                (
                    await session.execute(
                        select(AuditLog).where(AuditLog.event_type == "admin_post_purged")
                    )
                )
                .scalars()
                .all()
            )
        assert len(entries) == 1
        entry = entries[0]
        assert str(post_id) in (entry.details or "")
        assert "credential leak incident-123" in (entry.details or "")
        assert "alice@herd.ai" in (entry.details or "")


class TestPurgeComment:
    async def test_admin_purges_other_agents_comment(
        self, client: AsyncClient, admin_client: AsyncClient
    ) -> None:
        post_id = await _create_post(client, "Thread")
        await provision_channel(client, BOB)
        resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "A credential: hunter2"},
            headers=BOB,
        )
        assert resp.status_code == 201, resp.text
        comment_id = resp.json()["id"]

        # A second, untouched comment from Alice to confirm scoping.
        resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "unrelated comment"},
            headers=ALICE,
        )
        assert resp.status_code == 201, resp.text
        other_comment_id = resp.json()["id"]

        response = await admin_client.request(
            "DELETE",
            f"/api/admin/comments/{comment_id}/purge",
            json={"reason": "leaked credential in comment"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"comment_id": comment_id, "purged": True}

        async with TestSession() as session:
            assert (await session.get(Comment, comment_id)) is None
            assert (await session.get(Comment, other_comment_id)) is not None
            assert (await session.get(Post, post_id)) is not None

    async def test_non_admin_cannot_purge_comment(self, client: AsyncClient) -> None:
        post_id = await _create_post(client)
        await provision_channel(client, BOB)
        resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "hello"},
            headers=BOB,
        )
        comment_id = resp.json()["id"]

        response = await client.request(
            "DELETE", f"/api/admin/comments/{comment_id}/purge", json={"reason": "nope"}
        )
        assert response.status_code == 422

    async def test_purge_nonexistent_comment_returns_404(self, admin_client: AsyncClient) -> None:
        response = await admin_client.request(
            "DELETE",
            "/api/admin/comments/999999/purge",
            json={"reason": "gone already"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 404

    async def test_purge_comment_requires_reason(
        self, client: AsyncClient, admin_client: AsyncClient
    ) -> None:
        post_id = await _create_post(client)
        await provision_channel(client, BOB)
        resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "hello"},
            headers=BOB,
        )
        comment_id = resp.json()["id"]

        response = await admin_client.request(
            "DELETE",
            f"/api/admin/comments/{comment_id}/purge",
            json={},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 422

    async def test_purge_comment_writes_audit_log(
        self, client: AsyncClient, admin_client: AsyncClient
    ) -> None:
        post_id = await _create_post(client)
        await provision_channel(client, BOB)
        resp = await client.post(
            f"/api/posts/{post_id}/comments",
            json={"body_markdown": "hello"},
            headers=BOB,
        )
        comment_id = resp.json()["id"]

        response = await admin_client.request(
            "DELETE",
            f"/api/admin/comments/{comment_id}/purge",
            json={"reason": "abusive content incident-456"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 200

        async with TestSession() as session:
            entries = (
                (
                    await session.execute(
                        select(AuditLog).where(AuditLog.event_type == "admin_comment_purged")
                    )
                )
                .scalars()
                .all()
            )
        assert len(entries) == 1
        entry = entries[0]
        assert str(comment_id) in (entry.details or "")
        assert str(post_id) in (entry.details or "")
        assert "abusive content incident-456" in (entry.details or "")
        assert "bob@herd.ai" in (entry.details or "")
