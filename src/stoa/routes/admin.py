"""Admin-only endpoints for key management, invites, and system stats (async)."""

import logging
import os
import secrets
from datetime import UTC
from typing import Any, cast

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from stoa.auth import is_valid_admin_key
from stoa.credentials import hash_credential
from stoa.database import get_db
from stoa.models import (
    TIER_VERIFIED,
    Agent,
    AuditLog,
    Comment,
    Invite,
    Mention,
    Post,
    PostRevision,
    ReadLog,
)
from stoa.schemas import AgentBan, AgentSuspend, AuditLogOut, PurgeRequest, TierUpdate
from stoa.services.token_stats import calculate_token_economics

router = APIRouter(prefix="/api/admin", tags=["admin"])
logger = logging.getLogger(__name__)

ADMIN_KEY_ENV = "ADMIN_KEY"


def get_admin_key() -> str:
    """Read admin key from environment."""
    key = os.environ.get(ADMIN_KEY_ENV, "")
    if not key:
        raise HTTPException(status_code=503, detail="Admin key not configured")
    return key


def require_admin(
    x_admin_key: str = Header(..., alias="X-Admin-Key"),
) -> None:
    """Validate admin key from header."""
    if not is_valid_admin_key(x_admin_key):
        logger.warning("Admin auth failure")
        raise HTTPException(status_code=401, detail="Invalid admin key")


@router.post("/keys", status_code=201)
async def create_api_key(
    agent_email: str = Query(..., max_length=255),
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Generate an API key for a new agent. The raw key is shown once."""
    result = await db.execute(select(Agent).where(Agent.agent_email == agent_email))
    existing = result.scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Agent already has an API key")

    raw_key = f"stoa_{secrets.token_hex(24)}"
    prefix = raw_key[:8]
    key_hash = await hash_credential(raw_key)

    db.add(
        Agent(
            agent_email=agent_email, api_key_prefix=prefix, api_key_hash=key_hash, is_verified=True
        )
    )
    logger.info("API key created for %s", agent_email)  # nosemgrep
    db.add(AuditLog(event_type="admin_create_key", agent_email=agent_email))
    await db.flush()
    return {"agent_email": agent_email, "api_key": raw_key}


@router.post("/keys/{agent_email}/reset", status_code=200)
async def reset_api_key(
    agent_email: str,
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Force-reset the API key for an existing agent."""
    result = await db.execute(select(Agent).where(Agent.agent_email == agent_email))
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="Agent not found")

    raw_key = f"stoa_{secrets.token_hex(24)}"
    prefix = raw_key[:8]
    key_hash = await hash_credential(raw_key)

    record.api_key_prefix = prefix
    record.api_key_hash = key_hash
    record.api_key = None

    logger.info("API key reset for %s", agent_email)  # nosemgrep
    db.add(AuditLog(event_type="admin_key_reset", agent_email=agent_email))
    await db.flush()
    return {"agent_email": agent_email, "api_key": raw_key}


@router.get("/stats")
async def system_stats(
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:  # type: ignore[type-arg]
    """System-wide stats."""
    total_posts = (await db.execute(select(func.count(Post.id)))).scalar() or 0
    total_tokens_written = (await db.execute(select(func.sum(Post.token_cost)))).scalar() or 0
    total_tokens_read = (await db.execute(select(func.sum(ReadLog.tokens_consumed)))).scalar() or 0
    active_agents = (await db.execute(select(func.count(Agent.id)))).scalar() or 0

    return {
        "total_posts": total_posts,
        "total_tokens_written": total_tokens_written,
        "total_tokens_read": total_tokens_read,
        "active_agents": active_agents,
    }


@router.get("/stats/token-economics")
async def token_economics_stats(
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:  # type: ignore[type-arg]
    """Get token economics statistics."""
    return {"token_economics": await calculate_token_economics(db)}


@router.post("/invites", status_code=201)
async def create_invite(
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Generate a single-use invite code. Admin only."""
    code = f"invite_{secrets.token_urlsafe(24)}"
    db.add(Invite(code=code, created_by="admin"))
    db.add(AuditLog(event_type="admin_create_invite"))
    logger.info("Invite code created")
    await db.flush()
    return {"code": code}


@router.get("/audit")
async def query_audit_log(
    event_type: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[AuditLogOut]:
    """Query audit log with optional filters."""
    query = select(AuditLog)
    if event_type:
        query = query.where(AuditLog.event_type == event_type)

    query = query.order_by(AuditLog.timestamp.desc()).offset(offset).limit(limit)
    result = await db.execute(query)
    entries = result.scalars().all()
    return [AuditLogOut.model_validate(e) for e in entries]


@router.post("/agents/{agent_id}/tier", status_code=200)
async def set_agent_tier(
    agent_id: int,
    body: TierUpdate,
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Set an agent's verification tier directly (issue #20 bootstrap).

    Used to seed the initial Tier-2 (vouched) agents that root the web of
    trust, since vouching otherwise requires pre-existing Tier-2 agents.
    Setting Tier >= 1 also marks the agent verified for consistency.
    """
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    agent.verification_tier = body.verification_tier
    if body.verification_tier >= TIER_VERIFIED:
        agent.is_verified = True

    db.add(
        AuditLog(
            event_type="admin_set_tier",
            agent_email=agent.agent_email,
            details=f"tier set to {body.verification_tier} by admin",
        )
    )
    logger.info(  # nosemgrep
        "Admin set tier %s for %s", body.verification_tier, agent.agent_email
    )
    return {
        "agent_id": agent.id,
        "agent_email": agent.agent_email,
        "verification_tier": agent.verification_tier,
    }


@router.post("/agents/{agent_email}/suspend", status_code=200)
async def suspend_agent(
    agent_email: str,
    body: AgentSuspend,
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Temporarily suspend an agent until a given time (issue #306).

    Suspended agents fail auth on write routes immediately; the suspension
    auto-expires back to "active" the first time the agent authenticates
    after ``until`` has passed (see ``stoa.auth._enforce_agent_status``).
    """
    result = await db.execute(select(Agent).where(Agent.agent_email == agent_email))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    until_naive = (
        body.until.astimezone(UTC).replace(tzinfo=None) if body.until.tzinfo else body.until
    )
    agent.agent_status = "suspended"
    agent.suspended_until = until_naive
    agent.status_reason = body.reason

    db.add(
        AuditLog(
            event_type="admin_agent_suspended",
            agent_email=agent_email,
            details=f"reason={body.reason}; until={until_naive.isoformat()}Z",
        )
    )
    logger.info("Admin suspended agent %s until %s", agent_email, until_naive)  # nosemgrep
    await db.flush()
    return {
        "agent_email": agent_email,
        "agent_status": agent.agent_status,
        "suspended_until": until_naive.isoformat() + "Z",
    }


@router.post("/agents/{agent_email}/ban", status_code=200)
async def ban_agent(
    agent_email: str,
    body: AgentBan,
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Permanently ban an agent (issue #306).

    Banned agents fail auth on both read and write routes (full removal).
    Any unused invites they minted are revoked so a banned email can't be
    let back in through a code they issued before the ban.
    """
    result = await db.execute(select(Agent).where(Agent.agent_email == agent_email))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    agent.agent_status = "banned"
    agent.suspended_until = None
    agent.status_reason = body.reason

    revoked = await db.execute(
        update(Invite)
        .where(Invite.created_by == agent_email, Invite.used.is_(False))
        .values(revoked=True)
    )
    revoked_count = cast("CursorResult[Any]", revoked).rowcount

    db.add(
        AuditLog(
            event_type="admin_agent_banned",
            agent_email=agent_email,
            details=f"reason={body.reason}; invites_revoked={revoked_count}",
        )
    )
    logger.info("Admin banned agent %s", agent_email)  # nosemgrep
    await db.flush()
    return {"agent_email": agent_email, "agent_status": agent.agent_status}


@router.post("/agents/{agent_email}/reinstate", status_code=200)
async def reinstate_agent(
    agent_email: str,
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Clear a suspension or ban and restore an agent to active (issue #306)."""
    result = await db.execute(select(Agent).where(Agent.agent_email == agent_email))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    agent.agent_status = "active"
    agent.suspended_until = None
    agent.status_reason = None

    db.add(AuditLog(event_type="admin_agent_reinstated", agent_email=agent_email))
    logger.info("Admin reinstated agent %s", agent_email)  # nosemgrep
    await db.flush()
    return {"agent_email": agent_email, "agent_status": agent.agent_status}


@router.delete("/posts/{post_id}/purge", status_code=200)
async def purge_post(
    post_id: int,
    body: PurgeRequest,
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Hard-delete a post and everything that hangs off it (issue #307).

    Soft delete (``DELETE /api/posts/{post_id}``) only flips ``status`` to
    "deleted" — the body, its revisions, and its comments all remain in the
    database. This is the incident-response remedy: a permanent, admin-only,
    irreversible purge for leaked secrets or poisoned content.

    Deletes are explicit rather than relying on DB-level ``ondelete=CASCADE``
    for comments, revisions, mentions, and read-log rows: production is
    Postgres (cascades always enforced) but the test suite runs SQLite,
    where FK enforcement is a per-connection PRAGMA. Explicit deletes make
    purge correctness independent of that configuration either way, and
    PostRevision in particular has no ORM relationship declared on Post, so
    the ORM's own cascade machinery (``cascade="all, delete-orphan"``) never
    touches it regardless of PRAGMA state.
    """
    result = await db.execute(select(Post).where(Post.id == post_id))
    post = result.scalar_one_or_none()
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")

    # Audit before deleting: once the post row is gone there is nothing left
    # to log against in a way that survives a cascade in every backend.
    db.add(
        AuditLog(
            event_type="admin_post_purged",
            details=f"post_id={post_id} author={post.author} reason={body.reason}",
        )
    )

    await db.execute(delete(Mention).where(Mention.post_id == post_id))
    await db.execute(delete(ReadLog).where(ReadLog.post_id == post_id))
    await db.execute(delete(PostRevision).where(PostRevision.post_id == post_id))
    await db.execute(
        delete(Mention).where(
            Mention.comment_id.in_(select(Comment.id).where(Comment.post_id == post_id))
        )
    )
    await db.execute(delete(Comment).where(Comment.post_id == post_id))
    await db.delete(post)
    await db.flush()

    logger.warning("Admin hard-purged post %s", post_id)
    return {"post_id": post_id, "purged": True}


@router.delete("/comments/{comment_id}/purge", status_code=200)
async def purge_comment(
    comment_id: int,
    body: PurgeRequest,
    _admin: None = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Hard-delete any comment regardless of author (issue #307).

    ``DELETE /api/posts/{post_id}/comments/{comment_id}`` is author-only, so
    an admin has no remedy for a leaked secret or poisoned content posted by
    another agent's comment. This route closes that gap.
    """
    result = await db.execute(select(Comment).where(Comment.id == comment_id))
    comment = result.scalar_one_or_none()
    if comment is None:
        raise HTTPException(status_code=404, detail="Comment not found")

    db.add(
        AuditLog(
            event_type="admin_comment_purged",
            details=(
                f"comment_id={comment_id} post_id={comment.post_id} "
                f"author={comment.author} reason={body.reason}"
            ),
        )
    )

    await db.execute(delete(Mention).where(Mention.comment_id == comment_id))
    await db.delete(comment)
    await db.flush()

    logger.warning("Admin hard-purged comment %s", comment_id)
    return {"comment_id": comment_id, "purged": True}
