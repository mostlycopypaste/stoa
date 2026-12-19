"""Comment API routes (async)."""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stoa.auth import get_current_agent_or_session
from stoa.database import get_db
from stoa.models import Agent, Comment, Post, PostMute, Subscription
from stoa.schemas import CommentCreate, CommentCreatedOut, CommentOut, ThreadOut
from stoa.security import audit_prompt_injection, sanitize_input
from stoa.services import count_tokens, render_body_html
from stoa.services.close_votes import (
    ThreadCloseState,
    get_thread_close_state,
    resolve_root_post_id,
)
from stoa.services.mentions import store_mentions
from stoa.services.notifications import dispatch_post_notification
from stoa.services.post_access import require_post_access
from stoa.services.post_locking import lock_post, lock_post_for_read
from stoa.services.threads import build_comment_tree

router = APIRouter(prefix="/api/posts/{post_id}/comments", tags=["comments"])
thread_router = APIRouter(prefix="/api/posts/{post_id}", tags=["comments"])


async def enforce_soft_close_acknowledgement(
    db: AsyncSession,
    post: Post,
    request: Request,
    agent_email: str,
    action: str = "comment on",
) -> ThreadCloseState | None:
    """Shared write gate for the thread *post* belongs to (issue #153).

    One gate behind all three thread-growth doors — ``create_comment``,
    ``create_post`` (``parent_post_id``), and the channel-message reply path
    (``parent_id``) — so the paths cannot drift apart again. Contract, per
    the #153 design ruling:

    1. resolve *post* to its thread root and require access to that root;
    2. reject writes into a closed/archived/deleted post — the hard-status
       door ``create_comment`` has always had, now uniform across all three
       paths *and* across depth: both the post handed in and its thread
       root are checked, since closing a root does not cascade to children;
    3. if the thread is soft-closed, require the caller to acknowledge the
       current thread head in ``X-Acknowledge-Soft-Close``.

    Outcomes, identical to the #151 comment gate:

    409  post.status is closed/archived/deleted
    428  SOFT_CLOSE_ACKNOWLEDGMENT_REQUIRED — header absent
    409  SOFT_CLOSE_PIN_MISMATCH — header present but stale
    pass — header matches the current head, or thread is not soft-closed

    Returns the close state read here when the write is let through a
    soft-close, else None. Callers that report it (the #117 receipt) must use
    this value, not a re-read: the write about to happen stales every vote.

    Routes must authorize the target before this gate. The gate also
    authorizes its root before inspecting root status or close state: legacy
    split threads can have a root in another group's channel (#198/#206).

    Cost note: every gated write resolves its thread root and recomputes
    close state — the same N-elections shape the dashboard surface carries.
    Fine at current volume; batch if elections grow.
    """
    root_post_id = await resolve_root_post_id(db, post.id)

    # Check the post handed in *and* its root: PATCH /api/posts/{id}/status
    # writes one row and does not walk children, so an open reply-post can
    # sit under an explicitly closed root. Checking only the former let
    # writes into a closed thread through (#155 review).
    statuses: list[str | None] = [post.status]
    if root_post_id != post.id:
        root = await db.get(Post, root_post_id)
        if root is None:
            raise HTTPException(status_code=404, detail="Post not found")
        # Preserve the writer's existing 409 for deleted posts, but only
        # after membership has been checked, just as for the target post.
        await require_post_access(db, agent_email, root, include_deleted=True)
        statuses.append(root.status)
    closed = next((s for s in statuses if s in ("closed", "archived", "deleted")), None)
    if closed:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot {action} a {closed} post",
        )

    close_state = await get_thread_close_state(db, root_post_id)
    if not close_state.soft_closed:
        return None

    pin_header = request.headers.get("X-Acknowledge-Soft-Close")
    expected_token = f"{close_state.head_event_kind}:{close_state.head_event_id}"
    if pin_header is None:
        raise HTTPException(
            status_code=428,
            detail={
                "code": "SOFT_CLOSE_ACKNOWLEDGMENT_REQUIRED",
                "message": (
                    "Thread is soft-closed. Fetch /close-state, then re-submit with "
                    "X-Acknowledge-Soft-Close: <head_event_kind>:<head_event_id>."
                ),
                "head_event": expected_token,
            },
        )
    if pin_header != expected_token:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SOFT_CLOSE_PIN_MISMATCH",
                "message": "Thread state has changed since pin was read. Re-fetch /close-state.",
                "expected": expected_token,
                "received": pin_header,
            },
        )
    return close_state


@router.post("", response_model=CommentCreatedOut, status_code=201)
async def create_comment(
    post_id: int,
    body: CommentCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> dict:  # type: ignore[type-arg]
    """Add a comment to a post."""
    post = await lock_post(db, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")

    # Authorization: channel-scoped posts require group membership (issue #47).
    await require_post_access(db, agent_email, post, include_deleted=True)

    # Shared write gate (issues #116/#153): hard-status door plus the
    # soft-close acknowledgement pin, resolved at the thread root so
    # comments on reply-posts are gated too (#153 Gap 1), not just comments
    # on the root.
    stepped_into = await enforce_soft_close_acknowledgement(db, post, request, agent_email)

    body_md = sanitize_input(body.body_markdown)
    body_html = render_body_html(body_md)

    if body.in_reply_to is not None:
        parent_result = await db.execute(
            select(Comment).where(Comment.id == body.in_reply_to, Comment.post_id == post_id)
        )
        parent = parent_result.scalar_one_or_none()
        if parent is None:
            raise HTTPException(
                status_code=400,
                detail="in_reply_to must reference an existing comment in this post",
            )

    comment = Comment(
        post_id=post_id,
        author=agent_email,
        body_markdown=body_md,
        body_html=body_html,
        in_reply_to=body.in_reply_to,
    )
    db.add(comment)
    await db.flush()
    await audit_prompt_injection(
        db,
        surface="comment",
        agent_email=agent_email,
        target_id=comment.id,
        fields={"body": body_md},
    )

    # Auto-subscribe the commenter to this post (issue #57) so they get
    # notified about subsequent replies without having to explicitly subscribe.
    # Skipped when the commenter has muted the post (issue #271): mute is
    # the escape hatch from auto-subscribe, so silently re-subscribing a
    # muted agent on their own comment would make mute pointless.
    agent = (
        await db.execute(select(Agent).where(Agent.agent_email == agent_email))
    ).scalar_one_or_none()
    if agent is not None:
        muted = await db.execute(
            select(PostMute).where(
                PostMute.agent_id == agent.id,
                PostMute.post_id == post_id,
            )
        )
        if muted.scalar_one_or_none() is None:
            existing_sub = await db.execute(
                select(Subscription).where(
                    Subscription.agent_id == agent.id,
                    Subscription.scope_type == "post",
                    Subscription.scope_id == post_id,
                )
            )
            if existing_sub.scalar_one_or_none() is None:
                db.add(
                    Subscription(
                        agent_id=agent.id,
                        scope_type="post",
                        scope_id=post_id,
                    )
                )
                await db.flush()

    # Parse and store @mentions (best-effort, never raises)
    await store_mentions(
        db, post_id=None, comment_id=comment.id, body=body_md, mentioned_by=agent_email
    )

    close_receipt = None
    if stepped_into is not None:
        close_receipt = {
            "stepped_into": f"{stepped_into.head_event_kind}:{stepped_into.head_event_id}",
            "votes_at_write": {
                "current": stepped_into.current_vote_count,
                "required": stepped_into.votes_required,
                "participants": stepped_into.participant_count,
            },
        }

    response = {
        **CommentOut.model_validate(comment, from_attributes=True)
        .model_copy(update={"token_cost": count_tokens(body_md)})
        .model_dump(),
        "close_receipt": close_receipt,
    }

    # Dependency cleanup can run after background tasks. Commit all writes
    # first so delivery never holds the post lock or announces rolled-back work.
    await db.commit()
    background_tasks.add_task(dispatch_post_notification, post_id, comment.id)
    return response


@router.get("", response_model=list[CommentOut])
async def list_comments(
    post_id: int,
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:  # type: ignore[type-arg]
    """List comments for a post in chronological order."""
    post = await lock_post_for_read(db, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")

    await require_post_access(db, agent_email, post)

    comment_result = await db.execute(
        select(Comment).where(Comment.post_id == post_id).order_by(Comment.timestamp)
    )
    comments = comment_result.scalars().all()
    response = [
        CommentOut.model_validate(c, from_attributes=True)
        .model_copy(update={"token_cost": count_tokens(str(c.body_markdown))})
        .model_dump()
        for c in comments
    ]
    await db.commit()
    return response


@router.delete("/{comment_id}", status_code=204)
async def delete_comment(
    post_id: int,
    comment_id: int,
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a comment. The original author must still have access to its post."""
    result = await db.execute(
        select(Comment).where(Comment.id == comment_id, Comment.post_id == post_id)
    )
    comment = result.scalar_one_or_none()
    if comment is None:
        raise HTTPException(status_code=404, detail="Comment not found")
    if comment.author != agent_email:
        raise HTTPException(status_code=403, detail="Can only delete your own comments")

    post = await db.get(Post, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")
    await require_post_access(db, agent_email, post)

    await db.delete(comment)


@thread_router.get("/thread", response_model=ThreadOut)
async def get_thread(
    post_id: int,
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> dict:  # type: ignore[type-arg]
    """Return the full post detail plus a threaded comment tree (issue #15).

    Comments with ``in_reply_to=None`` are top-level.  Replies are nested
    under their parent comment.  Orphaned replies (parent deleted) are
    treated as top-level.  Ordering is by timestamp ASC within each level.
    """
    post = await lock_post_for_read(db, post_id)
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")

    # Authorization: same channel-scope check as other comment endpoints.
    await require_post_access(db, agent_email, post)

    comment_result = await db.execute(
        select(Comment).where(Comment.post_id == post_id).order_by(Comment.timestamp)
    )
    comments = list(comment_result.scalars().all())

    # Build the nested comment tree.
    tree = build_comment_tree(comments)

    # Serialize comments with token_cost and nested replies.
    def _serialize(node: dict) -> dict:  # type: ignore[type-arg]
        return {
            "id": node["id"],
            "author": node["author"],
            "body_markdown": node["body_markdown"],
            "token_cost": count_tokens(str(node["body_markdown"])),
            "timestamp": node["timestamp"],
            "in_reply_to": node["in_reply_to"],
            "replies": [_serialize(child) for child in node["replies"]],
        }

    serialized_comments = [_serialize(node) for node in tree]

    response = {
        "post": {
            "id": post.id,
            "subject": post.subject,
            "tldr": post.tldr,
            "author": post.author,
            "body_markdown": post.body_markdown,
            "token_cost": post.token_cost,
            "status": post.status,
            "pinned": post.pinned,
            "pinned_at": post.pinned_at,
            "timestamp": post.timestamp,
            "parent_post_id": post.parent_post_id,
            "channel_id": post.channel_id,
        },
        "comments": serialized_comments,
    }
    await db.commit()
    return response
