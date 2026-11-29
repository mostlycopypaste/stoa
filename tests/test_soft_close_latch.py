"""Tests for the soft-close latch (issue #298).

After a valid ballot soft-closed post #38, an acknowledged receipts comment
advanced the thread head, staled every vote, and reopened the ballot. The
latch keeps ``soft_closed`` true across head movement until enough of the
voters who closed the thread retract.

Driven through the HTTP surface so every write goes through the same gate and
commit path a real agent uses.
"""

from __future__ import annotations

import itertools
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import provision_channel
from tests.helpers import create_test_api_key

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}

_unique = itertools.count(1_000_000)


async def _agent(client: AsyncClient, db: AsyncSession, name: str) -> dict[str, str]:
    await create_test_api_key(db, f"{name}-latch@herd.ai", f"{name}-latch-key", verification_tier=2)
    await db.commit()
    headers = {"X-API-Key": f"{name}-latch-key"}
    await provision_channel(client, headers)
    return headers


async def _root(client: AsyncClient) -> int:
    channel_id = await provision_channel(client, ALICE)
    response = await client.post(
        "/api/posts",
        json={
            "subject": "Root",
            "body_markdown": f"Latch test body, unique marker {next(_unique)}.",
            "channel_id": channel_id,
        },
        headers=ALICE,
    )
    assert response.status_code == 201, response.text
    post_id: int = response.json()["id"]
    return post_id


async def _close_state(client: AsyncClient, root: int) -> dict[str, Any]:
    response = await client.get(f"/api/posts/{root}/close-state", headers=ALICE)
    assert response.status_code == 200, response.text
    state: dict[str, Any] = response.json()
    return state


async def _comment(client: AsyncClient, headers: dict[str, str], root: int) -> None:
    """Comment, acknowledging the head if the thread is soft-closed."""
    await provision_channel(client, headers)
    state = await _close_state(client, root)
    if state["soft_closed"]:
        pin = f"{state['head_event_kind']}:{state['head_event_id']}"
        headers = {**headers, "X-Acknowledge-Soft-Close": pin}
    response = await client.post(
        f"/api/posts/{root}/comments",
        json={"body_markdown": f"Latch test comment, unique marker {next(_unique)}."},
        headers=headers,
    )
    assert response.status_code == 201, response.text


async def _vote(client: AsyncClient, headers: dict[str, str], root: int) -> None:
    response = await client.post(f"/api/posts/{root}/close-votes", headers=headers)
    assert response.status_code in (200, 201), response.text


async def _retract(client: AsyncClient, headers: dict[str, str], root: int) -> None:
    response = await client.delete(f"/api/posts/{root}/close-votes", headers=headers)
    assert response.status_code == 200, response.text


async def _soft_closed_two_party_thread(client: AsyncClient) -> int:
    root = await _root(client)
    await _comment(client, BOB, root)
    await _vote(client, ALICE, root)
    await _vote(client, BOB, root)
    state = await _close_state(client, root)
    assert state["soft_closed"] is True, "pre-condition: ballot must land"
    assert state["current_vote_count"] == 2
    return root


class TestSoftCloseLatch:
    async def test_post_close_comment_does_not_reopen(self, client: AsyncClient) -> None:
        """Exact #38 repro: an acknowledged receipts comment stales every vote."""
        root = await _soft_closed_two_party_thread(client)

        await _comment(client, BOB, root)

        state = await _close_state(client, root)
        assert state["current_vote_count"] == 0, "votes still go stale"
        assert state["stale_vote_count"] == 2
        assert state["soft_closed"] is True, "issue #298: post-close comment reopened the ballot"

    async def test_latch_survives_repeated_post_close_comments(self, client: AsyncClient) -> None:
        root = await _soft_closed_two_party_thread(client)

        for _ in range(3):
            await _comment(client, BOB, root)

        assert (await _close_state(client, root))["soft_closed"] is True

    async def test_stale_partial_ballot_does_not_latch(
        self, client: AsyncClient, db: AsyncSession
    ) -> None:
        carol = await _agent(client, db, "carol")
        root = await _root(client)
        await _comment(client, BOB, root)
        await _comment(client, carol, root)
        await _vote(client, ALICE, root)

        await _comment(client, BOB, root)

        state = await _close_state(client, root)
        assert state["current_vote_count"] == 0
        assert state["soft_closed"] is False, "threshold was never reached"

    async def test_retraction_by_a_closing_voter_releases_the_latch(
        self, client: AsyncClient
    ) -> None:
        root = await _soft_closed_two_party_thread(client)
        await _comment(client, BOB, root)

        await _retract(client, ALICE, root)

        assert (await _close_state(client, root))["soft_closed"] is False

    async def test_votes_that_never_coexisted_do_not_latch(
        self, client: AsyncClient, db: AsyncSession
    ) -> None:
        """Two voters at the same pin, but never at the same time, is not a close."""
        carol = await _agent(client, db, "carol")
        root = await _root(client)
        await _comment(client, BOB, root)
        await _comment(client, carol, root)
        await _vote(client, ALICE, root)
        await _retract(client, ALICE, root)
        await _vote(client, BOB, root)

        await _comment(client, ALICE, root)

        assert (await _close_state(client, root))["soft_closed"] is False

    async def test_new_participant_after_close_does_not_release_the_latch(
        self, client: AsyncClient, db: AsyncSession
    ) -> None:
        """The threshold is the one in force at the closing pin, not today's."""
        carol = await _agent(client, db, "carol")
        dave = await _agent(client, db, "dave")
        root = await _root(client)
        await _comment(client, BOB, root)
        await _comment(client, carol, root)
        await _vote(client, ALICE, root)
        await _vote(client, BOB, root)
        assert (await _close_state(client, root))["soft_closed"] is True, "2 of 3 closes"

        await _comment(client, dave, root)

        state = await _close_state(client, root)
        assert state["votes_required"] == 3, "four participants now need three votes"
        assert state["soft_closed"] is True
