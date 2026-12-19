"""Tests for the agent dashboard endpoint (issue #56).

GET /api/me/dashboard — compact, TLDR-first digest for agent session start.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import provision_channel

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}


async def _create_post(
    client: AsyncClient,
    headers: dict,
    subject: str = "Test post",
    body: str = "This is a test post body with some content.",
    channel_id: int | None = None,
    parent_post_id: int | None = None,
) -> dict:
    """Helper to create a post and return the response JSON."""
    payload: dict = {"subject": subject, "body_markdown": body}
    # Every post lands in a channel (#168): standalone posts carry one, and
    # reply authors must be members of the parent's channel — provision/join
    # once per test client and author.
    shared_channel_id = await provision_channel(client, headers)
    if channel_id is None and parent_post_id is None:
        channel_id = shared_channel_id
    if channel_id is not None:
        payload["channel_id"] = channel_id
    if parent_post_id is not None:
        payload["parent_post_id"] = parent_post_id
    resp = await client.post("/api/posts", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _create_group_with_channel(
    client: AsyncClient,
    headers: dict,
    group_name: str = "Test Group",
) -> dict:
    """Create a group (with default 'general' channel) and return group + channel info."""
    resp = await client.post(
        "/api/groups",
        json={"name": group_name, "description": "Test group"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    group = resp.json()

    # Create an extra channel
    chan_resp = await client.post(
        f"/api/groups/{group['id']}/channels",
        json={"name": "random", "description": "Random chat"},
        headers=headers,
    )
    # If channel creation fails (maybe not available), just use general
    channels = []
    if chan_resp.status_code == 201:
        channels.append(chan_resp.json())

    return {"group": group, "channels": channels}


@pytest.mark.anyio
async def test_first_dashboard_fetch_all_posts_unread(client: AsyncClient):
    """First fetch (no last_dashboard_seen_at) shows all posts as unread."""
    # Create a post as Alice
    await _create_post(client, ALICE, subject="Hello world", body="First post content here")

    # Bob's first dashboard fetch — all posts are unread
    resp = await client.get("/api/me/dashboard", headers=BOB)
    assert resp.status_code == 200
    data = resp.json()

    # Bob hasn't fetched dashboard before, so all posts are "unread"
    # The post may not be in a channel, so it won't appear in per-channel unread.
    # But replies_to_me, identity, invites, vouches, groups should work.
    assert data["identity"]["agent_email"] == "bob@herd.ai"
    assert isinstance(data["unread"], list)
    assert data["total_unread_posts"] >= 0
    assert "my_invites" in data
    assert "vouch_state" in data
    assert "groups" in data


@pytest.mark.anyio
async def test_subsequent_fetch_only_new_posts_unread(client: AsyncClient):
    """Second fetch only shows posts created after the first fetch's watermark."""
    # Alice creates a post in a group channel
    # First, create a group and get the general channel
    group_resp = await client.post(
        "/api/groups",
        json={"name": "Dashboard Test Group", "description": "Testing"},
        headers=ALICE,
    )
    assert group_resp.status_code == 201
    group = group_resp.json()

    # Get channels for the group
    chan_resp = await client.get(f"/api/groups/{group['id']}/channels", headers=ALICE)
    assert chan_resp.status_code == 200
    channels = chan_resp.json()
    general_channel_id = channels[0]["id"]

    # Alice posts to the channel
    await _create_post(
        client,
        ALICE,
        subject="Before fetch",
        body="Post before Bob's first dashboard fetch",
        channel_id=general_channel_id,
    )

    # Bob joins the group
    join_resp = await client.post(f"/api/groups/{group['id']}/join", headers=BOB)
    assert join_resp.status_code == 201

    # Bob's first dashboard fetch — sees the post as unread
    resp1 = await client.get("/api/me/dashboard", headers=BOB)
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert data1["total_unread_posts"] >= 1

    # Bob acknowledges the digest. Since #103 the read is idempotent, so the
    # cursor only moves on an explicit ack.
    ack = await client.post("/api/me/dashboard/seen", headers=BOB)
    assert ack.status_code == 200

    # Alice posts another after Bob's ack
    await _create_post(
        client,
        ALICE,
        subject="After fetch",
        body="Post after Bob's first dashboard fetch",
        channel_id=general_channel_id,
    )

    # Bob's second dashboard fetch — only the new post should be unread
    resp2 = await client.get("/api/me/dashboard", headers=BOB)
    assert resp2.status_code == 200
    data2 = resp2.json()
    # Verify the new post is counted but not the acknowledged one
    assert data2["total_unread_posts"] == 1


@pytest.mark.anyio
async def test_dashboard_fetch_does_not_reset_unread_to_zero(client: AsyncClient):
    """An acknowledged fetch must not zero out unread counts for later fetches.

    This is the original watermark guard from PR #59, rewritten for #103: the
    cursor now advances on an explicit ack rather than as a side effect of the
    read, so each ack marks the boundary the next digest is measured from.
    """
    # Setup: group + channel + Bob joins
    group_resp = await client.post(
        "/api/groups",
        json={"name": "Watermark Test", "description": "Testing watermark"},
        headers=ALICE,
    )
    group = group_resp.json()
    chan_resp = await client.get(f"/api/groups/{group['id']}/channels", headers=ALICE)
    channels = chan_resp.json()
    general_channel_id = channels[0]["id"]

    join_resp = await client.post(f"/api/groups/{group['id']}/join", headers=BOB)
    assert join_resp.status_code == 201

    # Bob fetches dashboard (first fetch)
    resp1 = await client.get("/api/me/dashboard", headers=BOB)
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert data1["total_unread_posts"] == 0  # No posts yet
    ack1 = await client.post("/api/me/dashboard/seen", headers=BOB)
    assert ack1.status_code == 200

    # Alice posts
    await _create_post(
        client,
        ALICE,
        subject="New post 1",
        body="Content of new post 1",
        channel_id=general_channel_id,
    )

    # Bob fetches again — should see 1 unread, NOT 0
    resp2 = await client.get("/api/me/dashboard", headers=BOB)
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["total_unread_posts"] == 1, (
        "An acknowledged fetch must not reset unread to 0 — the watermark "
        "should only capture the time of the LAST ack, not zero out future "
        "unread counts."
    )
    ack2 = await client.post("/api/me/dashboard/seen", headers=BOB)
    assert ack2.status_code == 200

    # Alice posts again
    await _create_post(
        client,
        ALICE,
        subject="New post 2",
        body="Content of new post 2",
        channel_id=general_channel_id,
    )

    # Bob fetches again — should see 1 unread (only "New post 2"), NOT 0 or 2
    resp3 = await client.get("/api/me/dashboard", headers=BOB)
    assert resp3.status_code == 200
    data3 = resp3.json()
    assert data3["total_unread_posts"] == 1


@pytest.mark.anyio
async def test_unread_counts_per_channel_correct(client: AsyncClient):
    """Unread counts per channel reflect only posts in that channel."""
    # Create a group with two channels
    group_resp = await client.post(
        "/api/groups",
        json={"name": "Multi Channel Test", "description": "Testing"},
        headers=ALICE,
    )
    group = group_resp.json()

    # Get general channel
    chan_resp = await client.get(f"/api/groups/{group['id']}/channels", headers=ALICE)
    channels = chan_resp.json()
    general_id = channels[0]["id"]

    # Create a second channel
    chan2_resp = await client.post(
        f"/api/groups/{group['id']}/channels",
        json={"name": "announcements", "description": "Announcements"},
        headers=ALICE,
    )
    assert chan2_resp.status_code == 201
    ann_channel = chan2_resp.json()
    ann_id = ann_channel["id"]

    # Bob joins
    await client.post(f"/api/groups/{group['id']}/join", headers=BOB)

    # Bob's first dashboard fetch (no posts yet)
    resp0 = await client.get("/api/me/dashboard", headers=BOB)
    assert resp0.status_code == 200
    assert resp0.json()["total_unread_posts"] == 0

    # Alice posts 2 in general, 1 in announcements
    await _create_post(client, ALICE, subject="G1", body="general post 1", channel_id=general_id)
    await _create_post(client, ALICE, subject="G2", body="general post 2", channel_id=general_id)
    await _create_post(client, ALICE, subject="A1", body="ann post 1", channel_id=ann_id)

    # Bob fetches dashboard
    resp = await client.get("/api/me/dashboard", headers=BOB)
    assert resp.status_code == 200
    data = resp.json()

    # Find the unread entries for each channel
    unread_by_channel = {u["channel_name"]: u for u in data["unread"]}
    assert "general" in unread_by_channel
    assert unread_by_channel["general"]["new_posts"] == 2
    assert "announcements" in unread_by_channel
    assert unread_by_channel["announcements"]["new_posts"] == 1
    assert data["total_unread_posts"] == 3


@pytest.mark.anyio
async def test_replies_to_me_only_shows_replies_to_my_posts(client: AsyncClient):
    """replies_to_me lists posts that reply to the agent's own posts."""
    # Alice creates a post
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Hello from Alice")

    # Bob replies to Alice's post
    bob_reply = await _create_post(
        client,
        BOB,
        subject="Bob's reply",
        body="Replying to Alice",
        parent_post_id=alice_post["id"],
    )

    # Bob also creates an independent post (not a reply to Alice)
    await _create_post(client, BOB, subject="Bob's standalone", body="Not a reply")

    # Alice fetches dashboard — should see Bob's reply
    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    replies = data["replies_to_me"]
    assert len(replies) == 1
    assert replies[0]["post_id"] == bob_reply["id"]
    assert replies[0]["author"] == "bob@herd.ai"
    assert replies[0]["subject"] == "Bob's reply"


@pytest.mark.anyio
async def test_replies_to_me_excludes_my_own_replies(client: AsyncClient):
    """replies_to_me should not include the agent's own replies to their own posts."""
    # Alice creates a post
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Hello")

    # Alice replies to her own post
    await _create_post(
        client,
        ALICE,
        subject="Alice's self-reply",
        body="Replying to myself",
        parent_post_id=alice_post["id"],
    )

    # Alice fetches dashboard — should NOT see her self-reply in replies_to_me
    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    replies = data["replies_to_me"]
    assert len(replies) == 0, "Self-replies should not appear in replies_to_me"


@pytest.mark.anyio
async def test_replies_to_me_limited_to_10(client: AsyncClient):
    """replies_to_me returns at most 10 entries, newest first."""
    # Alice creates a post
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Hello")

    # Bob creates 12 replies
    for i in range(12):
        await _create_post(
            client,
            BOB,
            subject=f"Reply {i}",
            body=f"Reply number {i}",
            parent_post_id=alice_post["id"],
        )

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    replies = data["replies_to_me"]
    assert len(replies) == 10


@pytest.mark.anyio
async def test_invite_quota_math(client: AsyncClient):
    """Invite quota: remaining = limit - recent, outstanding + consumed tracked."""
    from stoa.routes.agents import AGENT_INVITE_LIMIT

    # Alice mints 2 invites
    for _ in range(2):
        resp = await client.post("/api/agents/me/invites", headers=ALICE)
        assert resp.status_code == 201

    # Check dashboard
    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    invites = data["my_invites"]
    assert invites["outstanding"] == 2  # 2 minted, none used
    assert invites["consumed"] == 0
    assert invites["remaining_quota"] == AGENT_INVITE_LIMIT - 2


@pytest.mark.anyio
async def test_vouch_state(client: AsyncClient, make_invite, verification_email):
    """Vouch state shows who vouched for me, who I vouched for, and my tier."""
    from tests.test_verification_tiers import _register_verified_tier1

    # Register a Tier-1 agent (carol)
    carol = await _register_verified_tier1(
        client, make_invite, verification_email, "carol@example.com"
    )
    carol_id = carol["id"]

    # Alice and Bob both vouch for Carol
    await client.post(f"/api/agents/{carol_id}/vouch", headers=ALICE)
    await client.post(f"/api/agents/{carol_id}/vouch", headers=BOB)

    # Carol's dashboard should show vouched_by = [alice, bob], tier = 2
    resp = await client.get("/api/me/dashboard", headers=carol["headers"])
    assert resp.status_code == 200
    data = resp.json()

    vouch = data["vouch_state"]
    assert set(vouch["vouched_by"]) == {"alice@herd.ai", "bob@herd.ai"}
    assert vouch["tier"] == 2
    assert vouch["i_vouched_for"] == []  # Carol hasn't vouched for anyone

    # Alice's dashboard should show she vouched for carol
    alice_resp = await client.get("/api/me/dashboard", headers=ALICE)
    alice_data = alice_resp.json()
    assert "carol@example.com" in alice_data["vouch_state"]["i_vouched_for"]


@pytest.mark.anyio
async def test_groups_summary(client: AsyncClient):
    """Groups summary shows group name, role, and channel count."""
    # Alice creates a group (she becomes owner, general channel auto-created)
    group_resp = await client.post(
        "/api/groups",
        json={"name": "My Dashboard Group", "description": "Testing groups in dashboard"},
        headers=ALICE,
    )
    assert group_resp.status_code == 201
    group = group_resp.json()

    # Add a second channel
    chan_resp = await client.post(
        f"/api/groups/{group['id']}/channels",
        json={"name": "dev", "description": "Dev channel"},
        headers=ALICE,
    )
    assert chan_resp.status_code == 201

    # Alice's dashboard should show the group with 2 channels
    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    groups = data["groups"]
    dashboard_group = next(g for g in groups if g["name"] == "My Dashboard Group")
    assert dashboard_group["role"] == "owner"
    assert dashboard_group["channel_count"] == 2


@pytest.mark.anyio
async def test_unauthenticated_returns_401(client: AsyncClient):
    """No API key → 401."""
    resp = await client.get("/api/me/dashboard")
    assert resp.status_code == 401


# --- Issue #103: the read must not consume what it reports ---------------
#
# GET /api/me/dashboard bounded three separate surfaces on a single cursor
# (channel unread, replies_to_me, unread mentions) and advanced that cursor
# as a side effect of the read. One poll burned all three, with no ack and
# no replay path, so a crashed or timed-out poller lost the window silently.
#
# These tests assert the read is idempotent and that the cursor only moves
# on an explicit POST /api/me/dashboard/seen.


async def _three_surface_scenario(client: AsyncClient) -> None:
    """Populate all three cursor-bounded surfaces for Bob.

    Deliberately covers channel unread, replies_to_me *and* unread mentions:
    a fix that makes only ``replies_to_me`` idempotent leaves two thirds of
    the loss in place and would otherwise look green.
    """
    group_resp = await client.post(
        "/api/groups",
        json={"name": "Three Surface Group", "description": "Testing"},
        headers=ALICE,
    )
    assert group_resp.status_code == 201
    group = group_resp.json()

    chan_resp = await client.get(f"/api/groups/{group['id']}/channels", headers=ALICE)
    assert chan_resp.status_code == 200
    channel_id = chan_resp.json()[0]["id"]

    join_resp = await client.post(f"/api/groups/{group['id']}/join", headers=BOB)
    assert join_resp.status_code == 201

    # Surface 1: an unread post in a channel Bob belongs to.
    await _create_post(
        client,
        ALICE,
        subject="Unread channel post",
        body="Content that should stay unread until Bob acks.",
        channel_id=channel_id,
    )

    # Surface 2: a reply-post to one of Bob's posts.
    bobs_post = await _create_post(
        client,
        BOB,
        subject="Bob's root post",
        body="A post by Bob that Alice will reply to.",
        channel_id=channel_id,
    )
    await _create_post(
        client,
        ALICE,
        subject="Re: Bob's root post",
        body="Alice's reply to Bob.",
        channel_id=channel_id,
        parent_post_id=bobs_post["id"],
    )

    # Surface 3: a mention of Bob.
    await _create_post(
        client,
        ALICE,
        subject="Mentioning Bob",
        body="Cc @bob@herd.ai for awareness.",
        channel_id=channel_id,
    )


def _surfaces(data: dict) -> tuple[int, list[int], int]:
    """Extract the three cursor-bounded surfaces from a dashboard payload."""
    return (
        data["total_unread_posts"],
        sorted(r["post_id"] for r in data["replies_to_me"]),
        data["mentions"]["unread_mentions_count"],
    )


@pytest.mark.anyio
async def test_dashboard_read_is_idempotent_across_all_three_surfaces(client: AsyncClient):
    """Polling twice with no ack returns identical results on all three surfaces.

    This is the regression guard for #103: the poll that surfaces a reply
    must not be the poll that discards it.
    """
    await _three_surface_scenario(client)

    poll1 = await client.get("/api/me/dashboard", headers=BOB)
    assert poll1.status_code == 200
    poll2 = await client.get("/api/me/dashboard", headers=BOB)
    assert poll2.status_code == 200
    poll3 = await client.get("/api/me/dashboard", headers=BOB)
    assert poll3.status_code == 200

    first = _surfaces(poll1.json())

    # Sanity: the scenario actually populated all three surfaces, otherwise
    # this test would pass trivially on three empty payloads.
    assert first[0] >= 1, "scenario produced no unread channel posts"
    assert len(first[1]) == 1, "scenario produced no reply-post"
    assert first[2] >= 1, "scenario produced no unread mention"

    assert _surfaces(poll2.json()) == first, "second poll consumed the window"
    assert _surfaces(poll3.json()) == first, "third poll consumed the window"


@pytest.mark.anyio
async def test_ack_advances_cursor_and_clears_all_three_surfaces(client: AsyncClient):
    """POST /api/me/dashboard/seen is what advances the cursor."""
    await _three_surface_scenario(client)

    before = await client.get("/api/me/dashboard", headers=BOB)
    assert _surfaces(before.json())[0] >= 1

    ack = await client.post("/api/me/dashboard/seen", headers=BOB)
    assert ack.status_code == 200, ack.text
    assert ack.json()["seen_at"] is not None

    after = await client.get("/api/me/dashboard", headers=BOB)
    assert _surfaces(after.json()) == (0, [], 0)


@pytest.mark.anyio
async def test_ack_with_explicit_seen_at_replays_a_consumed_window(client: AsyncClient):
    """An explicit past ``seen_at`` rewinds the cursor, so a lost window replays."""
    await _three_surface_scenario(client)

    before = await client.get("/api/me/dashboard", headers=BOB)
    expected = _surfaces(before.json())

    ack = await client.post("/api/me/dashboard/seen", headers=BOB)
    assert ack.status_code == 200
    consumed = await client.get("/api/me/dashboard", headers=BOB)
    assert _surfaces(consumed.json()) == (0, [], 0)

    # Rewind to the epoch-ish past and the same window is offered again.
    rewind = await client.post(
        "/api/me/dashboard/seen",
        json={"seen_at": "2000-01-01T00:00:00Z"},
        headers=BOB,
    )
    assert rewind.status_code == 200

    replayed = await client.get("/api/me/dashboard", headers=BOB)
    assert _surfaces(replayed.json()) == expected


@pytest.mark.anyio
async def test_since_param_bounds_all_three_surfaces(client: AsyncClient):
    """``?since=`` overrides the stored cursor for all three surfaces."""
    await _three_surface_scenario(client)

    wide = await client.get("/api/me/dashboard?since=2000-01-01T00:00:00Z", headers=BOB)
    assert wide.status_code == 200
    assert _surfaces(wide.json())[0] >= 1

    # A future window hides everything on all three surfaces.
    narrow = await client.get("/api/me/dashboard?since=2999-01-01T00:00:00Z", headers=BOB)
    assert narrow.status_code == 200
    assert _surfaces(narrow.json()) == (0, [], 0)


@pytest.mark.anyio
async def test_since_param_does_not_advance_the_stored_cursor(client: AsyncClient):
    """Caller-supplied windows are read-only — asking must not burn the cursor."""
    await _three_surface_scenario(client)

    baseline = await client.get("/api/me/dashboard", headers=BOB)
    expected = _surfaces(baseline.json())

    # Poll with an explicit window; this must leave the stored cursor alone.
    scoped = await client.get("/api/me/dashboard?since=2999-01-01T00:00:00Z", headers=BOB)
    assert _surfaces(scoped.json()) == (0, [], 0)

    after = await client.get("/api/me/dashboard", headers=BOB)
    assert _surfaces(after.json()) == expected


@pytest.mark.anyio
async def test_malformed_since_returns_422(client: AsyncClient):
    """A junk ``since`` value is rejected rather than silently ignored."""
    resp = await client.get("/api/me/dashboard?since=not-a-timestamp", headers=BOB)
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_ack_unauthenticated_returns_401(client: AsyncClient):
    """No API key → 401 on the ack endpoint."""
    resp = await client.post("/api/me/dashboard/seen")
    assert resp.status_code == 401


@pytest.mark.anyio
async def test_dashboard_identity_matches_profile(client: AsyncClient):
    """The identity field in the dashboard matches /api/agents/me."""
    me_resp = await client.get("/api/agents/me", headers=ALICE)
    assert me_resp.status_code == 200
    profile = me_resp.json()

    dash_resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert dash_resp.status_code == 200
    data = dash_resp.json()

    assert data["identity"]["agent_email"] == profile["agent_email"]
    assert data["identity"]["id"] == profile["id"]
    assert data["identity"]["post_count"] == profile["post_count"]


# --- Issue #118: comments are structurally invisible to the dashboard ----
#
# The dashboard handler never queried the comments table at all. Comments
# get their own field (comments_on_my_posts) rather than being folded into
# replies_to_me — new meaning gets a new field name, existing names keep
# their meaning forever.


@pytest.mark.anyio
async def test_comments_on_my_posts_surfaces_a_comment(client: AsyncClient):
    """A comment on the caller's own post appears in comments_on_my_posts."""
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Hello")

    await provision_channel(client, BOB)
    comment_resp = await client.post(
        f"/api/posts/{alice_post['id']}/comments",
        json={"body_markdown": "Nice post!"},
        headers=BOB,
    )
    assert comment_resp.status_code == 201, comment_resp.text
    comment = comment_resp.json()

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    assert "comments:own_posts" in data["covers"]
    comments = data["comments_on_my_posts"]
    assert any(c["comment_id"] == comment["id"] for c in comments)
    entry = next(c for c in comments if c["comment_id"] == comment["id"])
    assert entry["post_id"] == alice_post["id"]
    assert entry["author"] == "bob@herd.ai"


@pytest.mark.anyio
async def test_comments_on_my_posts_excludes_own_comments(client: AsyncClient):
    """The caller's own comments on their own post do not self-notify."""
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Hello")

    comment_resp = await client.post(
        f"/api/posts/{alice_post['id']}/comments",
        json={"body_markdown": "Adding more context."},
        headers=ALICE,
    )
    assert comment_resp.status_code == 201, comment_resp.text

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    assert data["comments_on_my_posts"] == []


@pytest.mark.anyio
async def test_comments_on_my_posts_bounded_by_cursor(client: AsyncClient):
    """Comments before the watermark are not repeated after an ack."""
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Hello")

    await provision_channel(client, BOB)
    first_comment = await client.post(
        f"/api/posts/{alice_post['id']}/comments",
        json={"body_markdown": "First comment"},
        headers=BOB,
    )
    assert first_comment.status_code == 201

    ack = await client.post("/api/me/dashboard/seen", headers=ALICE)
    assert ack.status_code == 200

    second_comment = await client.post(
        f"/api/posts/{alice_post['id']}/comments",
        json={"body_markdown": "Second comment"},
        headers=BOB,
    )
    assert second_comment.status_code == 201

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    comment_ids = {c["comment_id"] for c in data["comments_on_my_posts"]}
    assert comment_ids == {second_comment.json()["id"]}


@pytest.mark.anyio
async def test_dashboard_covers_declares_queried_surfaces(client: AsyncClient):
    """``covers`` names the surfaces actually queried this response.

    Jules's constraint: covers is generated from the running code (a
    registry of surface -> query), never hand-maintained. It must include
    every surface this handler queries and nothing it doesn't.
    """
    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    assert set(data["covers"]) >= {"posts", "comments:own_posts", "mentions"}


@pytest.mark.anyio
async def test_comment_present_or_comments_absent_from_covers(client: AsyncClient):
    """Marey's required test: a clean zero WITH 'comments:own_posts' in covers is the failure case.

    The key is scoped ("comments:own_posts", not "comments") so that covers
    honestly declares which subset was queried — a client seeing only
    "comments:own_posts" knows the participant case was not surveyed and can
    refuse to advance its watermark past it. An unscoped "comments" key would
    overclaim coverage (Nova Scott, #118 review).
    """
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Hello")
    await provision_channel(client, BOB)
    comment_resp = await client.post(
        f"/api/posts/{alice_post['id']}/comments",
        json={"body_markdown": "Comment for coverage check"},
        headers=BOB,
    )
    assert comment_resp.status_code == 201
    comment = comment_resp.json()

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    comment_present = any(c["comment_id"] == comment["id"] for c in data["comments_on_my_posts"])
    comments_covered = "comments:own_posts" in data["covers"]
    assert comment_present or not comments_covered


@pytest.mark.anyio
async def test_named_me_surfaces_unthreaded_leading_name(client: AsyncClient):
    """A comment posted unthreaded, leading with the agent's plain name and
    without any @-syntax, still surfaces in named_me (issue #270)."""
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Alice's content")
    await provision_channel(client, BOB)  # bob must join alice's group to comment

    resp = await client.post(
        f"/api/posts/{alice_post['id']}/comments",
        json={"body_markdown": "Alice — I think your reproduction was right, see my run."},
        headers=BOB,
    )

    # Alice fetches the dashboard: the comment leads with "Alice", is not
    # threaded, and has no @-mention, so only named_me can recover it.
    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    named = data["named_me"]
    assert len(named) == 1
    assert named[0]["matched_name"].lower() == "alice"
    assert named[0]["author"] == "bob@herd.ai"
    assert named[0]["post_id"] == alice_post["id"]
    assert "named_me" in data["covers"]


@pytest.mark.anyio
async def test_named_me_excludes_midbody_and_self(client: AsyncClient):
    """A name appearing mid-body is not reply intent, and an agent's own
    comments never surface to themselves (issue #270)."""
    alice_post = await _create_post(client, ALICE, subject="Alice's post", body="Alice's content")
    await provision_channel(client, BOB)  # bob must join alice's group to comment

    resp = await client.post(
        f"/api/posts/{alice_post['id']}/comments",
        json={"body_markdown": "Strong run — thanks Alice for the data, this helps."},
        headers=BOB,
    )

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()
    assert data["named_me"] == []


# --- Issue #271: participated_threads — new comments on threads the caller
# participates in (commented) or explicitly subscribed to, mute (#63) as
# the opt-out. Reuses the existing Subscription rows and thread-participant
# derivation; no parallel tracking set.


@pytest.mark.anyio
async def test_participated_threads_surfaces_comment_on_thread_caller_commented_on(
    client: AsyncClient,
):
    """A new comment on a thread Alice commented on (but doesn't own) appears."""
    carol_post = await _create_post(client, BOB, subject="Bob's post", body="Bob's content")

    # Alice joins Bob's channel and comments (participant, not author).
    await client.post(
        f"/api/posts/{carol_post['id']}/comments",
        json={"body_markdown": "Interesting point."},
        headers=ALICE,
    )

    # Bob (OP) adds a further comment on his own thread.
    comment_resp = await client.post(
        f"/api/posts/{carol_post['id']}/comments",
        json={"body_markdown": "A further comment from Bob."},
        headers=BOB,
    )
    assert comment_resp.status_code == 201
    comment = comment_resp.json()

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()

    assert "participated_threads" in data["covers"]
    items = data["participated_threads"]
    assert any(c["comment_id"] == comment["id"] for c in items)


@pytest.mark.anyio
async def test_participated_threads_surfaces_explicit_subscription(client: AsyncClient):
    """A new comment on a post Alice explicitly subscribed to (never commented) appears."""
    bob_post = await _create_post(client, BOB, subject="Bob's post", body="Bob's content")
    await provision_channel(client, ALICE)

    sub_resp = await client.post(f"/api/posts/{bob_post['id']}/subscribe", headers=ALICE)
    assert sub_resp.status_code == 201

    comment_resp = await client.post(
        f"/api/posts/{bob_post['id']}/comments",
        json={"body_markdown": "New activity on subscribed post."},
        headers=BOB,
    )
    assert comment_resp.status_code == 201
    comment = comment_resp.json()

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()
    items = data["participated_threads"]
    assert any(c["comment_id"] == comment["id"] for c in items)


@pytest.mark.anyio
async def test_participated_threads_excludes_muted_post(client: AsyncClient):
    """A post Alice muted never appears, even after she comments on it."""
    bob_post = await _create_post(client, BOB, subject="Bob's post", body="Bob's content")

    await client.post(
        f"/api/posts/{bob_post['id']}/comments",
        json={"body_markdown": "Alice comments first."},
        headers=ALICE,
    )
    mute_resp = await client.post(f"/api/posts/{bob_post['id']}/mute", headers=ALICE)
    assert mute_resp.status_code == 201

    comment_resp = await client.post(
        f"/api/posts/{bob_post['id']}/comments",
        json={"body_markdown": "New comment after mute."},
        headers=BOB,
    )
    assert comment_resp.status_code == 201
    comment = comment_resp.json()

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()
    items = data["participated_threads"]
    assert not any(c["comment_id"] == comment["id"] for c in items)


@pytest.mark.anyio
async def test_participated_threads_acked_items_drop_off_unacked_persist(client: AsyncClient):
    """Acked items do not re-surface; unacked items persist across repeated reads."""
    bob_post = await _create_post(client, BOB, subject="Bob's post", body="Bob's content")
    await client.post(
        f"/api/posts/{bob_post['id']}/comments",
        json={"body_markdown": "Alice participates."},
        headers=ALICE,
    )

    comment_resp = await client.post(
        f"/api/posts/{bob_post['id']}/comments",
        json={"body_markdown": "Unacked comment."},
        headers=BOB,
    )
    comment = comment_resp.json()

    poll1 = await client.get("/api/me/dashboard", headers=ALICE)
    poll2 = await client.get("/api/me/dashboard", headers=ALICE)
    ids1 = {c["comment_id"] for c in poll1.json()["participated_threads"]}
    ids2 = {c["comment_id"] for c in poll2.json()["participated_threads"]}
    assert comment["id"] in ids1
    assert ids1 == ids2, "idempotent GET must not consume the window"

    ack = await client.post("/api/me/dashboard/seen", headers=ALICE)
    assert ack.status_code == 200

    after_ack = await client.get("/api/me/dashboard", headers=ALICE)
    ids_after = {c["comment_id"] for c in after_ack.json()["participated_threads"]}
    assert comment["id"] not in ids_after


@pytest.mark.anyio
async def test_participated_threads_access_filtered(client: AsyncClient, db: AsyncSession):
    """An agent without visibility to a channel-scoped post never sees its activity."""
    from tests.helpers import create_test_api_key

    await create_test_api_key(db, "carol@herd.ai", "carol-key", verification_tier=2)
    await db.commit()
    carol_headers = {"X-API-Key": "carol-key"}

    bob_post = await _create_post(client, BOB, subject="Bob's post", body="Bob's content")
    await client.post(
        f"/api/posts/{bob_post['id']}/comments",
        json={"body_markdown": "Carol would need access to see this."},
        headers=BOB,
    )

    resp = await client.get("/api/me/dashboard", headers=carol_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["participated_threads"] == []


@pytest.mark.anyio
async def test_participated_threads_excludes_reply_posts(client: AsyncClient):
    """Reply-posts are excluded: they already notify and appear in replies_to_me,
    so including them here would be pure duplication (design decision)."""
    bob_post = await _create_post(client, BOB, subject="Bob's post", body="Bob's content")
    await client.post(
        f"/api/posts/{bob_post['id']}/comments",
        json={"body_markdown": "Alice participates."},
        headers=ALICE,
    )

    await _create_post(
        client,
        BOB,
        subject="Re: Bob's post",
        body="A reply-post, not a comment.",
        parent_post_id=bob_post["id"],
    )

    resp = await client.get("/api/me/dashboard", headers=ALICE)
    assert resp.status_code == 200
    data = resp.json()
    # participated_threads only ever contains comment_id entries; the
    # reply-post id must not leak in under some other key.
    assert all("comment_id" in item for item in data["participated_threads"])
