"""Deleted posts and revoked membership cannot be bypassed through alternate routes."""

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select

from stoa.models import (
    Agent,
    AuditLog,
    Channel,
    CloseVoteEvent,
    Comment,
    Group,
    Membership,
    Post,
    PostRevision,
    ReadLog,
    ThreadCloseVote,
)
from stoa.services.close_votes import cast_vote

from .conftest import TestSession

ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}
READ_PATHS = [
    "/api/posts/{post_id}",
    "/api/messages/{post_id}",
    "/api/posts/{post_id}/thread",
    "/api/posts/{post_id}/comments",
    "/api/posts/{post_id}/revisions",
    "/api/posts/{post_id}/close-state",
    "/api/posts/{post_id}/close-votes/history",
]
CLOSE_ROUTES = [
    ("GET", "close-state"),
    ("GET", "close-votes/history"),
    ("POST", "close-votes"),
    ("DELETE", "close-votes"),
]
AUTHOR_ROUTES = [
    ("PUT", "/api/posts/{post_id}", {"body_markdown": "Unauthorized edit"}, 200),
    ("DELETE", "/api/posts/{post_id}", None, 204),
    ("GET", "/api/posts/{post_id}/revisions", None, 200),
    ("PATCH", "/api/posts/{post_id}/status", {"status": "closed"}, 200),
    ("PATCH", "/api/posts/{post_id}/manage", {"status": "archived"}, 200),
    ("PATCH", "/api/posts/{post_id}/manage", {"channel_id": "destination"}, 200),
    ("DELETE", "/api/posts/{post_id}/comments/{comment_id}", None, 204),
    ("POST", "/api/posts/{post_id}/close-votes", None, 200),
    ("DELETE", "/api/posts/{post_id}/close-votes", None, 200),
]


@pytest.fixture
async def discussion() -> dict[str, int]:
    """Seed content, a revision and a vote while Alice is still a group member."""
    async with TestSession() as db:
        alice = (
            await db.execute(select(Agent).where(Agent.agent_email == "alice@herd.ai"))
        ).scalar_one()
        group = Group(name="Private discussion", visibility="private")
        destination_group = Group(name="Alice's other group")
        db.add_all([group, destination_group])
        await db.flush()
        channel = Channel(group_id=group.id, name="general")
        destination = Channel(group_id=destination_group.id, name="general")
        db.add_all(
            [
                channel,
                destination,
                Membership(agent_id=alice.id, group_id=group.id),
                Membership(agent_id=alice.id, group_id=destination_group.id),
            ]
        )
        await db.flush()
        post = Post(
            author=alice.agent_email,
            subject="Private subject",
            tldr="Private body",
            body_markdown="Private body",
            body_html="<p>Private body</p>",
            channel_id=channel.id,
        )
        db.add(post)
        await db.flush()
        comment = Comment(
            post_id=post.id,
            author=alice.agent_email,
            body_markdown="Private comment",
            body_html="<p>Private comment</p>",
        )
        revision = PostRevision(
            post_id=post.id,
            subject=post.subject,
            tldr="Private original",
            body_markdown="Private original",
            body_html="<p>Private original</p>",
            edited_by=alice.agent_email,
        )
        reply = Post(
            author=alice.agent_email,
            subject="Private reply",
            tldr="Reply body",
            body_markdown="Reply body",
            body_html="<p>Reply body</p>",
            channel_id=channel.id,
            parent_post_id=post.id,
        )
        db.add_all([comment, revision, reply])
        await db.flush()
        await cast_vote(db, post.id, alice.agent_email)
        await db.commit()
        return {
            "post_id": post.id,
            "reply_id": reply.id,
            "comment_id": comment.id,
            "group_id": group.id,
            "destination_id": destination.id,
        }


async def _make_standalone(discussion: dict[str, int]) -> None:
    """Exercise move authorization without trying to split a post thread."""
    async with TestSession() as db:
        await db.execute(delete(Post).where(Post.id == discussion["reply_id"]))
        await db.commit()


async def _snapshot(discussion: dict[str, int]) -> tuple[object, ...]:
    """Authorization failures must not write content, audit rows or vote history."""
    async with TestSession() as db:
        post = await db.get(Post, discussion["post_id"])
        counts = [
            await db.scalar(select(func.count()).select_from(model))
            for model in (
                Post,
                Comment,
                PostRevision,
                ReadLog,
                AuditLog,
                ThreadCloseVote,
                CloseVoteEvent,
            )
        ]
        vote = (await db.execute(select(ThreadCloseVote))).scalar_one_or_none()
        assert post is not None
        return (
            post.body_markdown,
            post.status,
            post.channel_id,
            post.updated_at,
            (vote.as_of_event_id, vote.created_at) if vote else None,
            *counts,
        )


@pytest.mark.parametrize("path", READ_PATHS)
@pytest.mark.parametrize("scoped", [True, False])
async def test_deleted_post_is_hidden_by_every_reader(
    client: AsyncClient, discussion: dict[str, int], path: str, scoped: bool
) -> None:
    async with TestSession() as db:
        post = await db.get(Post, discussion["post_id"])
        post.status = "deleted"
        if not scoped:
            post.channel_id = None
        await db.commit()
    before = await _snapshot(discussion)

    response = await client.get(path.format(**discussion), headers=ALICE)

    assert response.status_code == 404, response.text
    assert await _snapshot(discussion) == before


@pytest.mark.parametrize("path", READ_PATHS)
@pytest.mark.parametrize("status", ["closed", "archived"])
async def test_closed_and_archived_posts_remain_readable(
    client: AsyncClient, discussion: dict[str, int], path: str, status: str
) -> None:
    async with TestSession() as db:
        post = await db.get(Post, discussion["post_id"])
        post.status = status
        await db.commit()
    response = await client.get(path.format(**discussion), headers=ALICE)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("method,suffix", CLOSE_ROUTES)
@pytest.mark.parametrize("deleted_target", ["post_id", "reply_id"])
async def test_close_routes_reject_deleted_requested_post_or_root(
    client: AsyncClient,
    discussion: dict[str, int],
    method: str,
    suffix: str,
    deleted_target: str,
) -> None:
    async with TestSession() as db:
        post = await db.get(Post, discussion[deleted_target])
        post.status = "deleted"
        await db.commit()
    before = await _snapshot(discussion)

    response = await client.request(
        method, f"/api/posts/{discussion['reply_id']}/{suffix}", headers=ALICE
    )

    assert response.status_code == 404, response.text
    assert await _snapshot(discussion) == before


@pytest.mark.parametrize("method,path,payload,success", AUTHOR_ROUTES)
@pytest.mark.parametrize("member", [True, False])
async def test_author_privileges_require_current_membership(
    client: AsyncClient,
    discussion: dict[str, int],
    method: str,
    path: str,
    payload: dict[str, str | int] | None,
    success: int,
    member: bool,
) -> None:
    if not member:
        async with TestSession() as db:
            await db.execute(
                delete(Membership).where(Membership.group_id == discussion["group_id"])
            )
            await db.commit()
    if payload == {"channel_id": "destination"}:
        await _make_standalone(discussion)
        payload = {"channel_id": discussion["destination_id"]}
    before = await _snapshot(discussion)

    response = await client.request(
        method,
        path.format(**discussion),
        json=payload,
        headers={**ALICE, "X-Admin-Key": "invalid-admin-key"},
    )

    assert response.status_code == (success if member else 403), response.text
    if not member:
        assert await _snapshot(discussion) == before


@pytest.mark.parametrize("method,suffix", CLOSE_ROUTES)
@pytest.mark.parametrize("moved_target", ["post_id", "reply_id"])
async def test_close_routes_require_access_to_requested_post_and_root(
    client: AsyncClient,
    discussion: dict[str, int],
    method: str,
    suffix: str,
    moved_target: str,
) -> None:
    # Moving either row can leave root and reply in different groups.
    async with TestSession() as db:
        post = await db.get(Post, discussion[moved_target])
        post.channel_id = discussion["destination_id"]
        await db.execute(delete(Membership).where(Membership.group_id == discussion["group_id"]))
        await db.commit()
    before = await _snapshot(discussion)

    response = await client.request(
        method, f"/api/posts/{discussion['reply_id']}/{suffix}", headers=ALICE
    )

    assert response.status_code == 403, response.text
    assert await _snapshot(discussion) == before


def _thread_write_request(
    route: str, target_id: int, channel_id: int
) -> tuple[str, dict[str, str | int]]:
    payload: dict[str, str | int] = {"body_markdown": "A deliberate thread update."}
    if route == "comments":
        return f"/api/posts/{target_id}/comments", payload
    payload["subject"] = "Thread update"
    if route == "posts":
        payload["parent_post_id"] = target_id
        return "/api/posts", payload
    payload["parent_id"] = target_id
    return f"/api/channels/{channel_id}/messages", payload


@pytest.mark.parametrize("route", ["comments", "posts", "messages"])
@pytest.mark.parametrize("moved_target", ["post_id", "reply_id"])
@pytest.mark.parametrize("root_status", ["open", "closed"])
async def test_thread_writers_require_access_to_target_and_root_before_close_state(
    client: AsyncClient,
    discussion: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    moved_target: str,
    root_status: str,
) -> None:
    state = await client.get(f"/api/posts/{discussion['reply_id']}/close-state", headers=ALICE)
    assert state.status_code == 200
    assert state.json()["soft_closed"] is True
    pin = f"{state.json()['head_event_kind']}:{state.json()['head_event_id']}"

    # Recreate a historical split directly: #206 now prevents these moves.
    async with TestSession() as db:
        moved = await db.get(Post, discussion[moved_target])
        moved.channel_id = discussion["destination_id"]
        root = await db.get(Post, discussion["post_id"])
        root.status = root_status
        reply = await db.get(Post, discussion["reply_id"])
        channel_id = reply.channel_id
        await db.execute(delete(Membership).where(Membership.group_id == discussion["group_id"]))
        await db.commit()
    before = await _snapshot(discussion)
    denied_state = await client.get(
        f"/api/posts/{discussion['reply_id']}/close-state", headers=ALICE
    )
    assert denied_state.status_code == 403
    if moved_target == "reply_id":
        # The target itself remains readable; only root membership was lost.
        target = await client.get(f"/api/posts/{discussion['reply_id']}/comments", headers=ALICE)
        assert target.status_code == 200

    async def unexpected_close_state(*args, **kwargs):
        pytest.fail("Unauthorized writer computed root close state")

    monkeypatch.setattr("stoa.routes.comments.get_thread_close_state", unexpected_close_state)
    url, payload = _thread_write_request(route, discussion["reply_id"], channel_id)
    # Even a previously valid pin must not grant access or reveal a receipt.
    for supplied_pin in (None, "post:999999", pin):
        headers = dict(ALICE)
        if supplied_pin is not None:
            headers["X-Acknowledge-Soft-Close"] = supplied_pin
        response = await client.post(url, json=payload, headers=headers)
        assert response.status_code == denied_state.status_code, response.text
        assert response.json() == denied_state.json()
        assert "head_event" not in response.text
        assert "close_receipt" not in response.text
        assert await _snapshot(discussion) == before


@pytest.mark.parametrize("route", ["comments", "posts", "messages"])
@pytest.mark.parametrize("target", ["post_id", "reply_id"])
@pytest.mark.parametrize("soft_closed", [True, False])
async def test_thread_writers_preserve_normal_close_contract(
    client: AsyncClient,
    discussion: dict[str, int],
    route: str,
    target: str,
    soft_closed: bool,
) -> None:
    if not soft_closed:
        response = await client.delete(
            f"/api/posts/{discussion['post_id']}/close-votes", headers=ALICE
        )
        assert response.status_code == 200
    state = await client.get(f"/api/posts/{discussion[target]}/close-state", headers=ALICE)
    assert state.status_code == 200
    assert state.json()["soft_closed"] is soft_closed
    pin = f"{state.json()['head_event_kind']}:{state.json()['head_event_id']}"
    async with TestSession() as db:
        post = await db.get(Post, discussion[target])
        channel_id = post.channel_id
    url, payload = _thread_write_request(route, discussion[target], channel_id)
    headers = dict(ALICE)
    if soft_closed:
        response = await client.post(url, json=payload, headers=headers)
        assert response.status_code == 428, response.text
        assert response.json()["detail"]["head_event"] == pin
        response = await client.post(
            url, json=payload, headers={**headers, "X-Acknowledge-Soft-Close": "post:999999"}
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "SOFT_CLOSE_PIN_MISMATCH"
        headers["X-Acknowledge-Soft-Close"] = pin

    response = await client.post(url, json=payload, headers=headers)
    assert response.status_code == 201, response.text
    if route == "comments":
        expected_receipt = (
            {
                "stepped_into": pin,
                "votes_at_write": {"current": 1, "required": 1, "participants": 1},
            }
            if soft_closed
            else None
        )
        assert response.json()["close_receipt"] == expected_receipt
    else:
        assert "close_receipt" not in response.json()
    after = await client.get(f"/api/posts/{discussion[target]}/close-state", headers=ALICE)
    # A write stales the votes but does not reopen a closed ballot (#298).
    assert after.json()["current_vote_count"] == 0
    assert after.json()["soft_closed"] is soft_closed


@pytest.mark.parametrize(
    "method,path,payload,success",
    [
        route
        for route in AUTHOR_ROUTES
        if route[1].endswith(("revisions", "status", "manage"))
        or route[:2] == ("DELETE", "/api/posts/{post_id}")
    ],
)
async def test_existing_admin_privileges_do_not_require_source_membership(
    client: AsyncClient,
    discussion: dict[str, int],
    admin_headers: dict[str, str],
    method: str,
    path: str,
    payload: dict[str, str | int] | None,
    success: int,
) -> None:
    if payload == {"channel_id": "destination"}:
        # Destination membership is still required by the move endpoint.
        await _make_standalone(discussion)
        payload = {"channel_id": discussion["destination_id"]}
        headers = {**ALICE, **admin_headers}
        async with TestSession() as db:
            await db.execute(
                delete(Membership).where(Membership.group_id == discussion["group_id"])
            )
            await db.commit()
    else:
        headers = {**BOB, **admin_headers}
    response = await client.request(
        method, path.format(**discussion), json=payload, headers=headers
    )
    assert response.status_code == success, response.text


@pytest.mark.parametrize(
    "suffix,payload", [("status", {"status": "open"}), ("manage", {"status": "archived"})]
)
async def test_author_cannot_restore_deleted_post(
    client: AsyncClient, discussion: dict[str, int], suffix: str, payload: dict[str, str]
) -> None:
    async with TestSession() as db:
        post = await db.get(Post, discussion["post_id"])
        post.status = "deleted"
        await db.commit()
    before = await _snapshot(discussion)
    response = await client.patch(
        f"/api/posts/{discussion['post_id']}/{suffix}", json=payload, headers=ALICE
    )
    assert response.status_code == 404, response.text
    assert await _snapshot(discussion) == before


@pytest.mark.parametrize("member", [True, False])
async def test_first_close_vote_requires_current_membership(
    client: AsyncClient, discussion: dict[str, int], member: bool
) -> None:
    async with TestSession() as db:
        await db.execute(delete(ThreadCloseVote))
        if not member:
            await db.execute(
                delete(Membership).where(Membership.group_id == discussion["group_id"])
            )
        await db.commit()
    before = await _snapshot(discussion)

    response = await client.post(f"/api/posts/{discussion['post_id']}/close-votes", headers=ALICE)

    assert response.status_code == (201 if member else 403), response.text
    if not member:
        assert await _snapshot(discussion) == before


@pytest.mark.parametrize("method,path,payload,success", AUTHOR_ROUTES)
async def test_legacy_unscoped_author_privileges_remain_available(
    client: AsyncClient,
    discussion: dict[str, int],
    method: str,
    path: str,
    payload: dict[str, str | int] | None,
    success: int,
) -> None:
    async with TestSession() as db:
        for post_id in (discussion["post_id"], discussion["reply_id"]):
            post = await db.get(Post, post_id)
            post.channel_id = None
        await db.execute(delete(Membership).where(Membership.group_id == discussion["group_id"]))
        await db.commit()
    if payload == {"channel_id": "destination"}:
        await _make_standalone(discussion)
        payload = {"channel_id": discussion["destination_id"]}

    response = await client.request(method, path.format(**discussion), json=payload, headers=ALICE)

    assert response.status_code == success, response.text


@pytest.mark.parametrize(
    "method,suffix,payload",
    [
        ("GET", "revisions", None),
        ("PATCH", "status", {"status": "open"}),
        ("PATCH", "manage", {"status": "archived"}),
    ],
)
async def test_admin_can_review_and_restore_deleted_posts(
    client: AsyncClient,
    discussion: dict[str, int],
    admin_headers: dict[str, str],
    method: str,
    suffix: str,
    payload: dict[str, str] | None,
) -> None:
    async with TestSession() as db:
        post = await db.get(Post, discussion["post_id"])
        post.status = "deleted"
        await db.commit()

    response = await client.request(
        method,
        f"/api/posts/{discussion['post_id']}/{suffix}",
        json=payload,
        headers={**BOB, **admin_headers},
    )

    assert response.status_code == 200, response.text
