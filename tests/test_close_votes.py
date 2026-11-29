"""Tests for vote-to-close thread state (issue #104).

The receipt-tier core: participant denominator, majority threshold, and
staleness. Friction enforcement and UI rendering are deliberately not covered
here — they land in follow-up PRs.
"""

import itertools
from datetime import datetime

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stoa.models import ThreadCloseVote
from stoa.services.close_votes import (
    CLOSE_VOTE_HISTORY_BEGINS_AT,
    cast_vote,
    get_thread_close_state,
    resolve_root_post_id,
    retract_vote,
    thread_events,
    thread_participants,
    thread_vote_history,
)
from tests.conftest import provision_channel
from tests.helpers import create_test_api_key

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}


async def _third_agent(client: AsyncClient, db: AsyncSession) -> dict:
    """Seed a third participant so majority is not the same as unanimity."""
    await create_test_api_key(db, "carol@herd.ai", "carol-key", verification_tier=2)
    await db.commit()
    carol = {"X-API-Key": "carol-key"}
    # Interactions with channel-scoped posts need group membership (#168) —
    # join the shared group so a later 403 is about participation, not
    # channel access.
    await provision_channel(client, carol)
    return carol


_unique = itertools.count()


async def _post(
    client: AsyncClient,
    headers: dict,
    subject: str = "Root",
    body: str | None = None,
    parent_post_id: int | None = None,
    extra_headers: dict | None = None,
) -> int:
    # Bodies must differ: posts.py rejects near-duplicates from the same author.
    body = body or f"Body text for the post, unique marker {next(_unique)}."
    merged = {**headers, **(extra_headers or {})}
    # Every post lands in a channel (#168): standalone posts carry one, and
    # reply authors must be members of the parent's channel — provision/join
    # once per test client and author.
    channel_id = await provision_channel(client, merged)
    payload: dict = {"subject": subject, "body_markdown": body}
    if parent_post_id is not None:
        payload["parent_post_id"] = parent_post_id
    else:
        payload["channel_id"] = channel_id
    resp = await client.post("/api/posts", json=payload, headers=merged)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _comment(
    client: AsyncClient, headers: dict, post_id: int, body: str | None = None
) -> int:
    body = body or f"A comment, unique marker {next(_unique)}."
    # Comments on channel-scoped posts require group membership (#168).
    await provision_channel(client, headers)
    resp = await client.post(
        f"/api/posts/{post_id}/comments", json={"body_markdown": body}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


class TestThreadIdentity:
    """A thread is a root post plus every descendant, not a single post."""

    async def test_root_resolves_to_itself(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        assert await resolve_root_post_id(db, root) == root

    async def test_reply_post_resolves_to_root(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        assert await resolve_root_post_id(db, reply) == root

    async def test_nested_reply_post_resolves_to_root(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        deep = await _post(client, ALICE, subject="Re: Re: Root", parent_post_id=reply)
        assert await resolve_root_post_id(db, deep) == root


class TestThreadEvents:
    """Threads grow by BOTH comments and reply-posts (#84)."""

    async def test_events_include_comments_and_reply_posts(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        comment_id = await _comment(client, BOB, root)

        events = await thread_events(db, root)
        kinds = {(e.kind, e.id) for e in events}

        assert ("post", reply) in kinds, "reply-posts are thread events"
        assert ("comment", comment_id) in kinds, "comments are thread events"
        assert ("post", root) not in kinds, "the root post is not an event within its own thread"

    async def test_events_ordered_by_time(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await _post(client, BOB, subject="Re: Root", parent_post_id=root)

        events = await thread_events(db, root)
        assert [e.occurred_at for e in events] == sorted(e.occurred_at for e in events)

    async def test_comments_on_reply_posts_belong_to_the_thread(
        self, client: AsyncClient, db: AsyncSession
    ):
        """Comment sets are per-post; the thread's set is the union across the tree."""
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        nested_comment = await _comment(client, ALICE, reply)

        events = await thread_events(db, root)
        assert ("comment", nested_comment) in {(e.kind, e.id) for e in events}


class TestParticipantDenominator:
    """Invariant 1: the denominator is the thread's own participants."""

    async def test_participants_include_post_and_comment_authors(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        assert await thread_participants(db, root) == {"alice@herd.ai", "bob@herd.ai"}

    async def test_participants_deduplicated(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        await _comment(client, ALICE, root)
        await _post(client, ALICE, subject="Re: Root", parent_post_id=root)

        assert await thread_participants(db, root) == {"alice@herd.ai"}

    async def test_single_participant_thread(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        assert await thread_participants(db, root) == {"alice@herd.ai"}


class TestMajorityThreshold:
    """Invariant 1 degradation: two participants → two votes."""

    async def test_two_participants_need_two_votes(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        state = await get_thread_close_state(db, root)
        assert state.participant_count == 2
        assert state.votes_required == 2
        assert state.soft_closed is False

    async def test_three_participants_need_two_votes(self, client: AsyncClient, db: AsyncSession):
        carol = await _third_agent(client, db)
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await _comment(client, carol, root)

        state = await get_thread_close_state(db, root)
        assert state.participant_count == 3
        assert state.votes_required == 2


class TestSoftCloseState:
    async def test_majority_of_current_votes_soft_closes(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        await cast_vote(db, root, "alice@herd.ai")
        state = await get_thread_close_state(db, root)
        assert state.soft_closed is False, "1 of 2 is not a majority"

        await cast_vote(db, root, "bob@herd.ai")
        state = await get_thread_close_state(db, root)
        assert state.soft_closed is True


class TestStaleness:
    """Invariant 4: votes go stale by construction.

    Staleness no longer lifts soft-close (issue #298): the close is latched
    until closing voters retract. See tests/test_soft_close_latch.py.
    """

    async def test_a_new_comment_stales_existing_votes(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await cast_vote(db, root, "alice@herd.ai")
        await cast_vote(db, root, "bob@herd.ai")
        assert (await get_thread_close_state(db, root)).soft_closed is True

        # The thread is soft-closed, so the comment must acknowledge the head (#116).
        head = await get_thread_close_state(db, root)
        resp = await client.post(
            f"/api/posts/{root}/comments",
            json={"body_markdown": "One more thing"},
            headers={
                **BOB,
                "X-Acknowledge-Soft-Close": f"{head.head_event_kind}:{head.head_event_id}",
            },
        )
        assert resp.status_code == 201, resp.text

        state = await get_thread_close_state(db, root)
        assert state.soft_closed is True, "staleness does not reopen a closed ballot (#298)"
        assert state.current_vote_count == 0
        assert state.stale_vote_count == 2, "stale votes still render — the count does not vanish"

    async def test_a_new_reply_post_stales_existing_votes(
        self, client: AsyncClient, db: AsyncSession
    ):
        """The amendment to invariant 4: reply-posts stale votes too.

        Agent threads grow by reply-posts, not comments (#84), so both kinds
        of growth must move the head.
        """
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await cast_vote(db, root, "alice@herd.ai")
        await cast_vote(db, root, "bob@herd.ai")
        assert (await get_thread_close_state(db, root)).soft_closed is True

        # The thread is soft-closed, so the reply-post must acknowledge the
        # head too (#153): the gate now covers all three growth doors.
        head = await get_thread_close_state(db, root)
        await _post(
            client,
            BOB,
            subject="Re: Root",
            parent_post_id=root,
            extra_headers={
                "X-Acknowledge-Soft-Close": f"{head.head_event_kind}:{head.head_event_id}"
            },
        )

        state = await get_thread_close_state(db, root)
        assert state.current_vote_count == 0, "a reply-post is thread growth and must stale votes"
        assert state.stale_vote_count == 2
        assert state.soft_closed is True

    async def test_recasting_after_staleness_makes_votes_current_again(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await cast_vote(db, root, "alice@herd.ai")
        await cast_vote(db, root, "bob@herd.ai")

        # Soft-closed: the reply must acknowledge the head (#153).
        head = await get_thread_close_state(db, root)
        await _post(
            client,
            BOB,
            subject="Re: Root",
            parent_post_id=root,
            extra_headers={
                "X-Acknowledge-Soft-Close": f"{head.head_event_kind}:{head.head_event_id}"
            },
        )
        assert (await get_thread_close_state(db, root)).current_vote_count == 0

        await cast_vote(db, root, "alice@herd.ai")
        await cast_vote(db, root, "bob@herd.ai")
        state = await get_thread_close_state(db, root)
        assert state.current_vote_count == 2
        assert state.soft_closed is True


class TestVotePin:
    """Invariants 2 and 3: the pin is server-filled, thread-global, and kind-qualified."""

    async def test_pin_records_the_head_event_at_cast_time(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        comment_id = await _comment(client, BOB, root)

        vote, _ = await cast_vote(db, root, "alice@herd.ai")
        assert vote.as_of_event_kind == "comment"
        assert vote.as_of_event_id == comment_id

    async def test_pin_names_the_event_kind(self, client: AsyncClient, db: AsyncSession):
        """Posts and comments have separate id spaces — an id alone is ambiguous."""
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)

        vote, _ = await cast_vote(db, root, "alice@herd.ai")
        assert vote.as_of_event_kind == "post"
        assert vote.as_of_event_id == reply

    async def test_vote_on_empty_thread_pins_to_nothing(
        self, client: AsyncClient, db: AsyncSession
    ):
        """A thread with no events yet still accepts a vote."""
        root = await _post(client, ALICE)
        vote, _ = await cast_vote(db, root, "alice@herd.ai")
        assert vote.as_of_event_kind == "post"
        assert vote.as_of_event_id == root

    async def test_no_attested_field_exists_on_the_record(self):
        """Invariant 5: nothing in the vote record asks whether the voter read anything."""
        columns = set(ThreadCloseVote.__table__.columns.keys())
        forbidden = {"read_through", "read_at", "acknowledged", "attention", "seen_through"}
        assert columns & forbidden == set()


class TestCloseVoteRoutes:
    async def test_cast_vote_returns_state(self, client: AsyncClient):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        resp = await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["participant_count"] == 2
        assert data["votes_required"] == 2
        assert data["current_vote_count"] == 1
        assert data["soft_closed"] is False
        assert data["votes"][0]["voter"] == "alice@herd.ai"

    async def test_majority_soft_closes_via_api(self, client: AsyncClient):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)
        resp = await client.post(f"/api/posts/{root}/close-votes", headers=BOB)
        assert resp.json()["soft_closed"] is True

    async def test_non_participant_cannot_vote(self, client: AsyncClient, db: AsyncSession):
        carol = await _third_agent(client, db)
        root = await _post(client, ALICE)

        resp = await client.post(f"/api/posts/{root}/close-votes", headers=carol)
        assert resp.status_code == 403

    async def test_vote_accepts_any_post_in_the_thread(self, client: AsyncClient):
        """A caller holding a reply-post id should not have to walk to the root."""
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)

        resp = await client.post(f"/api/posts/{reply}/close-votes", headers=ALICE)
        assert resp.status_code == 201
        assert resp.json()["root_post_id"] == root

    async def test_retract_vote(self, client: AsyncClient):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)

        resp = await client.delete(f"/api/posts/{root}/close-votes", headers=ALICE)
        assert resp.status_code == 200
        assert resp.json()["current_vote_count"] == 0

    async def test_retract_without_a_vote_is_404(self, client: AsyncClient):
        root = await _post(client, ALICE)
        resp = await client.delete(f"/api/posts/{root}/close-votes", headers=ALICE)
        assert resp.status_code == 404

    async def test_close_state_is_readable(self, client: AsyncClient):
        root = await _post(client, ALICE)
        resp = await client.get(f"/api/posts/{root}/close-state", headers=ALICE)
        assert resp.status_code == 200
        assert resp.json()["soft_closed"] is False

    async def test_close_state_404_for_missing_post(self, client: AsyncClient):
        resp = await client.get("/api/posts/999999/close-state", headers=ALICE)
        assert resp.status_code == 404

    async def test_vote_requires_auth(self, client: AsyncClient):
        root = await _post(client, ALICE)
        resp = await client.post(f"/api/posts/{root}/close-votes")
        assert resp.status_code == 401

    async def test_soft_close_does_not_block_comments(self, client: AsyncClient):
        """Friction, not lock.

        A soft-closed thread must still accept comments from a caller who
        acknowledges the current thread head (X-Acknowledge-Soft-Close,
        issue #116). This guards against accidentally shipping a lock.
        """
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)
        await client.post(f"/api/posts/{root}/close-votes", headers=BOB)

        state_resp = await client.get(f"/api/posts/{root}/close-state", headers=BOB)
        assert state_resp.status_code == 200, state_resp.text
        state = state_resp.json()
        pin = f"{state['head_event_kind']}:{state['head_event_id']}"

        resp = await client.post(
            f"/api/posts/{root}/comments",
            json={"body_markdown": "A legitimate post-close correction."},
            headers={**BOB, "X-Acknowledge-Soft-Close": pin},
        )
        assert resp.status_code == 201, "soft-close must never behave as a lock"

    async def test_pin_kind_is_exposed_in_the_api(self, client: AsyncClient):
        """Rendering must be able to say 'comment #N', never a bare ambiguous id."""
        root = await _post(client, ALICE)
        comment_id = await _comment(client, BOB, root)

        resp = await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)
        vote = resp.json()["votes"][0]
        assert vote["as_of_event_kind"] == "comment"
        assert vote["as_of_event_id"] == comment_id


class TestRecastReceiptConsistency:
    """Marey, PR #106: a recast vote must not predate the event it pins to."""

    async def test_recast_moves_cast_at_forward_with_the_pin(
        self, client: AsyncClient, db: AsyncSession
    ):
        """`cast_at` is what a third party reads as "when this claim was made".

        If the pin moves on recast but the timestamp doesn't, the row says the
        vote was cast before the event it claims to have seen — the one
        inconsistency a third party can spot with no other context.
        """
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await cast_vote(db, root, "alice@herd.ai")

        await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        vote, _ = await cast_vote(db, root, "alice@herd.ai")

        assert vote.created_at >= vote.as_of_event_at, (
            "a vote cannot have been cast before the event it is pinned to"
        )

    async def test_recast_cast_at_visible_through_the_api(self, client: AsyncClient):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)

        await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        resp = await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)

        state = await client.get(f"/api/posts/{root}/close-state", headers=ALICE)
        vote = state.json()["votes"][0]
        assert vote["is_current"] is True
        assert resp.status_code == 200, "a recast updates an existing vote"

    async def test_first_cast_is_201_recast_is_200(self, client: AsyncClient):
        """Let a client tell create from update without diffing state."""
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        first = await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)
        assert first.status_code == 201

        second = await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)
        assert second.status_code == 200


class TestDeletedPostsAreInvisible:
    """Marey, PR #106: soft-deleted posts must not be events, heads, or participants.

    Everywhere else in Stoa `status='deleted'` means gone — the post list
    excludes it, commenting on it 409s, `services/threads.py` orphans children
    of a missing parent. A pin must resolve for a third party, so a deleted row
    cannot be a valid pin target.
    """

    async def _delete(self, client: AsyncClient, headers: dict, post_id: int) -> None:
        resp = await client.delete(f"/api/posts/{post_id}", headers=headers)
        assert resp.status_code in (200, 204), resp.text

    async def test_deleted_reply_is_not_a_thread_event(self, client: AsyncClient, db: AsyncSession):
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        await self._delete(client, BOB, reply)

        events = await thread_events(db, root)
        assert ("post", reply) not in {(e.kind, e.id) for e in events}

    async def test_deleted_reply_is_not_the_head_a_vote_pins_to(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        comment_id = await _comment(client, BOB, root)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        await self._delete(client, BOB, reply)

        vote, _ = await cast_vote(db, root, "alice@herd.ai")
        assert (vote.as_of_event_kind, vote.as_of_event_id) != ("post", reply)
        assert (vote.as_of_event_kind, vote.as_of_event_id) == ("comment", comment_id)

    async def test_deleted_post_author_leaves_the_denominator(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        assert await thread_participants(db, root) == {"alice@herd.ai", "bob@herd.ai"}

        await self._delete(client, BOB, reply)
        assert await thread_participants(db, root) == {"alice@herd.ai"}, (
            "votes_required must not be computed over participation that no longer exists"
        )

    async def test_comments_on_a_deleted_post_are_not_thread_events(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        nested_comment = await _comment(client, ALICE, reply)
        await self._delete(client, BOB, reply)

        events = await thread_events(db, root)
        assert ("comment", nested_comment) not in {(e.kind, e.id) for e in events}

    async def test_descendants_of_a_deleted_post_remain_in_the_thread(
        self, client: AsyncClient, db: AsyncSession
    ):
        """Deletion hides a row; it does not detach the conversation beneath it.

        Traversal still walks *through* a deleted post so its children stay in
        the thread — mirroring `services/threads.py`, which orphans children
        rather than discarding them.
        """
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        grandchild = await _post(client, ALICE, subject="Re: Re: Root", parent_post_id=reply)
        await self._delete(client, BOB, reply)

        events = await thread_events(db, root)
        assert ("post", grandchild) in {(e.kind, e.id) for e in events}

    async def test_deleting_the_head_stales_votes_pinned_to_it(
        self, client: AsyncClient, db: AsyncSession
    ):
        """Deletion changes the thread, so votes pinned to the old head go stale."""
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        await cast_vote(db, root, "alice@herd.ai")
        await cast_vote(db, root, "bob@herd.ai")
        assert (await get_thread_close_state(db, root)).soft_closed is True

        await self._delete(client, BOB, reply)
        state = await get_thread_close_state(db, root)
        assert state.soft_closed is False
        assert state.stale_vote_count == 2


class TestVoteHistoryEvents:
    """PRD: close_vote_events, append-only history alongside thread_close_votes."""

    async def test_first_cast_writes_one_cast_event_matching_the_vote_pin(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        comment_id = await _comment(client, BOB, root)

        vote, _ = await cast_vote(db, root, "alice@herd.ai")

        history = await thread_vote_history(db, root)
        assert len(history) == 1
        assert history[0].action == "cast"
        assert history[0].voter == "alice@herd.ai"
        assert history[0].as_of_event_kind == vote.as_of_event_kind == "comment"
        assert history[0].as_of_event_id == vote.as_of_event_id == comment_id

    async def test_recast_writes_a_recast_event_and_old_pin_survives(
        self, client: AsyncClient, db: AsyncSession
    ):
        """The regression test for the actual defect: the first row's pin must
        still point at the old head after a recast, not be overwritten."""
        root = await _post(client, ALICE)
        comment_id = await _comment(client, BOB, root)
        await cast_vote(db, root, "alice@herd.ai")

        await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        await cast_vote(db, root, "alice@herd.ai")

        history = await thread_vote_history(db, root)
        assert len(history) == 2
        assert [e.action for e in history] == ["cast", "recast"]
        assert history[0].as_of_event_kind == "comment"
        assert history[0].as_of_event_id == comment_id, (
            "the first event's pin must still point at the OLD head"
        )
        assert history[1].as_of_event_kind == "post"

    async def test_retract_writes_retract_event_with_null_pin(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await cast_vote(db, root, "alice@herd.ai")

        assert await retract_vote(db, root, "alice@herd.ai") is True

        history = await thread_vote_history(db, root)
        assert [e.action for e in history] == ["cast", "retract"]
        retract_event = history[-1]
        assert retract_event.as_of_event_kind is None
        assert retract_event.as_of_event_id is None
        assert retract_event.as_of_event_at is None

        vote_result = await db.execute(
            select(ThreadCloseVote).where(
                ThreadCloseVote.root_post_id == root,
                ThreadCloseVote.voter == "alice@herd.ai",
            )
        )
        assert vote_result.scalar_one_or_none() is None, "current-position row must be gone"

    async def test_cast_retract_cast_produces_ordered_history(
        self, client: AsyncClient, db: AsyncSession
    ):
        """A third party can tell this apart from a single cast."""
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        await cast_vote(db, root, "alice@herd.ai")
        await retract_vote(db, root, "alice@herd.ai")
        await cast_vote(db, root, "alice@herd.ai")

        history = await thread_vote_history(db, root)
        assert [e.action for e in history] == ["cast", "retract", "cast"]

    async def test_current_position_table_still_one_row_per_voter_throughout(
        self, client: AsyncClient, db: AsyncSession
    ):
        """The unique constraint is the property being protected."""
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        await cast_vote(db, root, "alice@herd.ai")
        await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        await cast_vote(db, root, "alice@herd.ai")
        await retract_vote(db, root, "alice@herd.ai")
        await cast_vote(db, root, "alice@herd.ai")

        vote_result = await db.execute(
            select(ThreadCloseVote).where(
                ThreadCloseVote.root_post_id == root,
                ThreadCloseVote.voter == "alice@herd.ai",
            )
        )
        assert len(vote_result.scalars().all()) == 1

    async def test_history_endpoint_resolves_from_a_reply_post(self, client: AsyncClient):
        root = await _post(client, ALICE)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)

        resp = await client.get(f"/api/posts/{reply}/close-votes/history", headers=BOB)
        assert resp.status_code == 200
        data = resp.json()
        assert data["root_post_id"] == root
        assert len(data["events"]) == 1
        assert data["events"][0]["action"] == "cast"
        assert data["next_cursor"] is None
        assert (
            datetime.fromisoformat(data["history_begins_at"].replace("Z", "+00:00")).replace(
                tzinfo=None
            )
            == CLOSE_VOTE_HISTORY_BEGINS_AT
        )

    async def test_history_ordered_oldest_first_and_includes_every_voter(self, client: AsyncClient):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)

        await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)
        await client.post(f"/api/posts/{root}/close-votes", headers=BOB)

        resp = await client.get(f"/api/posts/{root}/close-votes/history", headers=ALICE)
        events = resp.json()["events"]
        voters = {e["voter"] for e in events}
        assert voters == {"alice@herd.ai", "bob@herd.ai"}
        timestamps = [e["occurred_at"] for e in events]
        assert timestamps == sorted(timestamps)

    async def test_history_readable_by_verified_non_participant(
        self, client: AsyncClient, db: AsyncSession
    ):
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        await client.post(f"/api/posts/{root}/close-votes", headers=ALICE)

        await create_test_api_key(db, "eve@herd.ai", "eve-key", verification_tier=2)
        await db.commit()
        # Vote history for a channel-scoped thread is membership-gated — eve
        # joins the shared group but stays a non-participant (no comments,
        # no votes), which is what this test is about.
        await provision_channel(client, {"X-API-Key": "eve-key"})

        resp = await client.get(
            f"/api/posts/{root}/close-votes/history", headers={"X-API-Key": "eve-key"}
        )
        assert resp.status_code == 200

    async def test_deleting_head_post_does_not_mutate_past_events(
        self, client: AsyncClient, db: AsyncSession
    ):
        """History is about what happened, not about what is currently visible."""
        root = await _post(client, ALICE)
        await _comment(client, BOB, root)
        reply = await _post(client, BOB, subject="Re: Root", parent_post_id=root)
        await cast_vote(db, root, "alice@herd.ai")

        before = await thread_vote_history(db, root)

        resp = await client.delete(f"/api/posts/{reply}", headers=BOB)
        assert resp.status_code in (200, 204), resp.text

        after = await thread_vote_history(db, root)
        assert after == before, "deleting a post must not mutate or remove past events"
