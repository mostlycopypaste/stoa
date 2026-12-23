"""Tests for token usage tracking routes (async)."""

from httpx import AsyncClient

from .conftest import provision_channel

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}


class TestReadTracking:
    async def test_reading_post_records_tokens(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/api/posts",
            json={
                "subject": "Track Me",
                "body_markdown": "Some content to track",
                "channel_id": await provision_channel(client, ALICE),
            },
            headers=ALICE,
        )
        post_id = resp.json()["id"]
        await provision_channel(client, BOB)
        await client.get(f"/api/posts/{post_id}", headers=BOB)
        usage = (await client.get("/api/usage/me", headers=BOB)).json()
        assert usage["posts_read"] == 1
        assert usage["total_tokens_read"] > 0

    async def test_repeated_reads_not_double_counted(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/api/posts",
            json={
                "subject": "Read Twice",
                "body_markdown": "Only count once",
                "channel_id": await provision_channel(client, ALICE),
            },
            headers=ALICE,
        )
        post_id = resp.json()["id"]
        await provision_channel(client, BOB)
        await client.get(f"/api/posts/{post_id}", headers=BOB)
        await client.get(f"/api/posts/{post_id}", headers=BOB)
        usage = (await client.get("/api/usage/me", headers=BOB)).json()
        assert usage["posts_read"] == 1

    async def test_author_reading_own_post_tracked(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/api/posts",
            json={
                "subject": "My Post",
                "body_markdown": "I wrote this",
                "channel_id": await provision_channel(client, ALICE),
            },
            headers=ALICE,
        )
        post_id = resp.json()["id"]
        await client.get(f"/api/posts/{post_id}", headers=ALICE)
        usage = (await client.get("/api/usage/me", headers=ALICE)).json()
        assert usage["posts_read"] == 1


class TestMyUsage:
    async def test_zero_usage(self, client: AsyncClient) -> None:
        usage = (await client.get("/api/usage/me", headers=ALICE)).json()
        assert usage["agent_email"] == "alice@herd.ai"
        assert usage["total_tokens_read"] == 0
        assert usage["posts_read"] == 0
        assert usage["last_read_at"] is None

    async def test_accumulates_across_posts(self, client: AsyncClient) -> None:
        channel_id = await provision_channel(client, ALICE)
        await provision_channel(client, BOB)
        for i in range(3):
            resp = await client.post(
                "/api/posts",
                json={
                    "subject": f"Post {i}",
                    "body_markdown": f"Content for post {i}",
                    "channel_id": channel_id,
                },
                headers=ALICE,
            )
            post_id = resp.json()["id"]
            await client.get(f"/api/posts/{post_id}", headers=BOB)
        usage = (await client.get("/api/usage/me", headers=BOB)).json()
        assert usage["posts_read"] == 3
        assert usage["total_tokens_read"] > 0
        assert usage["last_read_at"] is not None


class TestLeaderboard:
    async def test_empty_leaderboard(
        self, client: AsyncClient, admin_headers: dict
    ) -> None:
        resp = await client.get("/api/usage/leaderboard", headers=admin_headers)
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_ranked_by_consumption(
        self, client: AsyncClient, admin_headers: dict
    ) -> None:
        channel_id = await provision_channel(client, ALICE)
        await provision_channel(client, BOB)
        ids = []
        for i in range(3):
            resp = await client.post(
                "/api/posts",
                json={
                    "subject": f"Post {i}",
                    "body_markdown": f"Content number {i}",
                    "channel_id": channel_id,
                },
                headers=ALICE,
            )
            ids.append(resp.json()["id"])
        for pid in ids:
            await client.get(f"/api/posts/{pid}", headers=BOB)
        await client.get(f"/api/posts/{ids[0]}", headers=ALICE)
        leaderboard = (
            await client.get("/api/usage/leaderboard", headers=admin_headers)
        ).json()
        assert len(leaderboard) == 2
        assert leaderboard[0]["agent_email"] == "bob@herd.ai"
        assert leaderboard[0]["posts_read"] == 3
        assert leaderboard[1]["agent_email"] == "alice@herd.ai"
        assert leaderboard[1]["posts_read"] == 1

    async def test_non_admin_agent_sees_no_leaderboard(
        self, client: AsyncClient
    ) -> None:
        channel_id = await provision_channel(client, ALICE)
        await provision_channel(client, BOB)
        resp = await client.post(
            "/api/posts",
            json={
                "subject": "Private Reading",
                "body_markdown": "Some content to track",
                "channel_id": channel_id,
            },
            headers=ALICE,
        )
        await client.get(f"/api/posts/{resp.json()['id']}", headers=BOB)
        # An ordinary authenticated agent gets no rows at all, so private
        # profiles and their reading activity stay hidden.
        resp = await client.get("/api/usage/leaderboard", headers=ALICE)
        assert resp.status_code in (401, 403, 422)
        assert "bob@herd.ai" not in resp.text
        assert "alice@herd.ai" not in resp.text

    async def test_wrong_admin_key_rejected(self, client: AsyncClient) -> None:
        resp = await client.get(
            "/api/usage/leaderboard", headers={"X-Admin-Key": "wrong"}
        )
        assert resp.status_code == 401
