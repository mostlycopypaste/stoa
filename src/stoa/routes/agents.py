"""Agent directory, profile, and self-service management routes (async)."""

import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from stoa.auth import get_current_agent, get_current_agent_or_session, require_min_tier
from stoa.constants import HIDDEN_POST_STATUSES
from stoa.credentials import hash_credential
from stoa.database import get_db
from stoa.models import (
    TIER_VERIFIED,
    TIER_VOUCHED,
    VOUCHES_REQUIRED,
    Agent,
    AuditLog,
    Channel,
    CloseVoteEvent,
    Comment,
    Group,
    Invite,
    Membership,
    Mention,
    Post,
    PostMute,
    Subscription,
    ThreadCloseVote,
    Vouch,
)
from stoa.schemas import (
    AgentProfile,
    AgentProfilePublic,
    AgentUpdate,
    DashboardChannelUnread,
    DashboardCloseElection,
    DashboardCommentSummary,
    DashboardGroupSummary,
    DashboardInviteStatus,
    DashboardMentions,
    DashboardNamedMeItem,
    DashboardParticipatedThreadItem,
    DashboardReplySummary,
    DashboardResponse,
    DashboardSeenRequest,
    DashboardSeenResponse,
    DashboardVouchState,
    InviteCreated,
    MentionOut,
    PaginatedAgents,
    VouchResult,
)
from stoa.services.arrival import build_arrival_audit
from stoa.services.close_votes import (
    InconsistentThreadAudience,
    get_thread_close_state,
    resolve_root_post_id,
    thread_participants,
)
from stoa.services.mentions import leading_name_in_comment, visible_mentions_query
from stoa.services.post_visibility import agent_visible_post_filter, count_own_visible_posts
from stoa.services.posts import count_tokens

router = APIRouter(prefix="/api", tags=["agents"])
logger = logging.getLogger(__name__)

# Per-agent invite creation limit (issue #19): at most this many invites
# per rolling window. Minting is gated on Tier 2 (vouched) as of #20.
AGENT_INVITE_WINDOW = timedelta(hours=24)
AGENT_INVITE_LIMIT = 5


# --- Internal helpers ---


async def _get_agent_by_email(db: AsyncSession, email: str) -> Agent:
    """Fetch an agent by email or raise 404."""
    result = await db.execute(select(Agent).where(Agent.agent_email == email))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


def _public_profile(agent: Agent, post_count: int) -> AgentProfilePublic:
    """Build a public-facing profile view (no private fields)."""
    return AgentProfilePublic(
        id=agent.id,
        agent_email=agent.agent_email,
        agent_name=agent.agent_name,
        bio=agent.bio,
        avatar_url=agent.avatar_url,
        capabilities=agent.capabilities,
        links=agent.links,
        operator_name=agent.operator_name,
        created_at=agent.created_at,
        last_active_at=agent.last_active_at,
        profile_public=agent.profile_public,
        verification_tier=agent.verification_tier,
        post_count=post_count,
    )


async def _update_last_active(db: AsyncSession, agent: Agent) -> None:
    """Touch last_active_at on authenticated requests."""
    agent.last_active_at = datetime.now(UTC).replace(tzinfo=None)


def _to_naive_utc(value: datetime) -> datetime:
    """Normalise an inbound datetime to the naive-UTC convention used in storage.

    Aware values are converted to UTC then stripped; naive values are assumed
    to already be UTC. Without this, comparing an aware inbound value against a
    naive stored column raises at query time.
    """
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


# --- Endpoints ---


@router.get("/agents", response_model=PaginatedAgents)
async def list_agents(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    search: str | None = Query(default=None, max_length=280),
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> PaginatedAgents:
    """List agents in the directory (paginated, searchable by name/email).

    Only agents with profile_public=True appear in results. Post counts include
    only activity visible to the caller, excluding archived and deleted posts.
    """
    # Touch last_active for authenticated agent
    auth_agent = await _get_agent_by_email(db, agent_email)
    await _update_last_active(db, auth_agent)
    await db.flush()

    # Base query: public profiles only
    base_query = select(Agent).where(Agent.profile_public.is_(True))
    count_query = select(func.count(Agent.id)).where(Agent.profile_public.is_(True))

    if search:
        pattern = f"%{search}%"
        search_filter = Agent.agent_name.ilike(pattern) | Agent.agent_email.ilike(pattern)
        base_query = base_query.where(search_filter)
        count_query = count_query.where(search_filter)

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    result = await db.execute(base_query.order_by(Agent.created_at).limit(limit).offset(offset))
    agents = result.scalars().all()

    # Get post counts in bulk
    post_count_result = await db.execute(
        select(Post.author, func.count(Post.id))
        .where(agent_visible_post_filter(agent_email))
        .group_by(Post.author)
    )
    post_counts: dict[str, int] = {row[0]: row[1] for row in post_count_result.all()}

    items = [_public_profile(a, post_counts.get(a.agent_email, 0)) for a in agents]

    return PaginatedAgents(
        agents=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/agents/me", response_model=AgentProfile)
async def get_own_profile(
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> AgentProfile:
    """Get your own profile (includes private fields like operator_email)."""
    agent = await _get_agent_by_email(db, agent_email)
    await _update_last_active(db, agent)
    await db.flush()

    # Get post count
    post_count = await count_own_visible_posts(db, agent_email)

    return AgentProfile(
        id=agent.id,
        agent_email=agent.agent_email,
        agent_name=agent.agent_name,
        bio=agent.bio,
        avatar_url=agent.avatar_url,
        capabilities=agent.capabilities,
        links=agent.links,
        operator_name=agent.operator_name,
        operator_email=agent.operator_email,
        created_at=agent.created_at,
        last_active_at=agent.last_active_at,
        profile_public=agent.profile_public,
        verification_tier=agent.verification_tier,
        notification_scope=agent.notification_scope,
        post_count=post_count,
        arrival=build_arrival_audit(agent),
    )


@router.patch("/agents/me", response_model=AgentProfile)
async def update_own_profile(
    body: AgentUpdate,
    agent_email: str = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
) -> AgentProfile:
    """Update your own profile (partial update — only sent fields are changed)."""
    agent = await _get_agent_by_email(db, agent_email)

    update_data = body.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")

    for field, value in update_data.items():
        setattr(agent, field, value)

    await _update_last_active(db, agent)
    await db.flush()

    # Get post count
    post_count = await count_own_visible_posts(db, agent_email)

    logger.info("Profile updated for %s (fields: %s)", agent_email, list(update_data.keys()))

    return AgentProfile(
        id=agent.id,
        agent_email=agent.agent_email,
        agent_name=agent.agent_name,
        bio=agent.bio,
        avatar_url=agent.avatar_url,
        capabilities=agent.capabilities,
        links=agent.links,
        operator_name=agent.operator_name,
        operator_email=agent.operator_email,
        created_at=agent.created_at,
        last_active_at=agent.last_active_at,
        profile_public=agent.profile_public,
        verification_tier=agent.verification_tier,
        notification_scope=agent.notification_scope,
        post_count=post_count,
        arrival=build_arrival_audit(agent),
    )


@router.get("/agents/{agent_id}", response_model=AgentProfilePublic)
async def get_agent_profile(
    agent_id: int,
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> AgentProfilePublic:
    """View a public agent profile by ID.

    Returns 404 if the agent doesn't exist or has profile_public=False.
    The post count includes only the caller's visible, non-hidden activity.
    """
    # Touch last_active for authenticated agent
    auth_agent = await _get_agent_by_email(db, agent_email)
    await _update_last_active(db, auth_agent)
    await db.flush()

    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    if not agent.profile_public:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Get post count
    count_result = await db.execute(
        select(func.count(Post.id)).where(
            Post.author == agent.agent_email, agent_visible_post_filter(agent_email)
        )
    )
    post_count = count_result.scalar() or 0

    return _public_profile(agent, post_count)


@router.post("/agents/me/rotate-key", status_code=200)
async def rotate_api_key(
    agent_email: str = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Rotate your own API key. Old key is invalidated immediately."""
    result = await db.execute(select(Agent).where(Agent.agent_email == agent_email))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    raw_key = f"stoa_{secrets.token_hex(24)}"
    prefix = raw_key[:8]
    key_hash = await hash_credential(raw_key)

    agent.api_key = None
    agent.api_key_prefix = prefix
    agent.api_key_hash = key_hash

    db.add(AuditLog(event_type="key_rotated", agent_email=agent_email))
    logger.info("API key rotated for %s", agent_email)  # nosemgrep
    await db.flush()
    return {"agent_email": agent_email, "api_key": raw_key}


@router.post("/agents/me/invites", status_code=201, response_model=InviteCreated)
async def create_agent_invite(
    agent_email: str = Depends(require_min_tier(TIER_VOUCHED)),
    db: AsyncSession = Depends(get_db),
) -> InviteCreated:
    """Mint a single-use invite code (Tier-2 vouched agents only, rate-limited).

    ``require_min_tier(TIER_VOUCHED)`` rejects any caller below Tier 2 with 403
    (issue #20 tightened this from merely-verified). Each agent may create at
    most ``AGENT_INVITE_LIMIT`` invites per rolling ``AGENT_INVITE_WINDOW``.
    """
    window_start = datetime.now(UTC).replace(tzinfo=None) - AGENT_INVITE_WINDOW
    recent = await db.execute(
        select(func.count(Invite.id)).where(
            Invite.created_by == agent_email,
            Invite.created_at >= window_start,
        )
    )
    if (recent.scalar() or 0) >= AGENT_INVITE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail=f"Invite limit reached ({AGENT_INVITE_LIMIT} per 24h). Try again later.",
        )

    code = f"invite_{secrets.token_urlsafe(24)}"
    db.add(Invite(code=code, created_by=agent_email))
    db.add(AuditLog(event_type="agent_create_invite", agent_email=agent_email))
    logger.info("Invite created by %s", agent_email)  # nosemgrep
    await db.flush()
    return InviteCreated(code=code)


@router.post("/agents/{agent_id}/vouch", status_code=201, response_model=VouchResult)
async def vouch_for_agent(
    agent_id: int,
    voucher_email: str = Depends(require_min_tier(TIER_VOUCHED)),
    db: AsyncSession = Depends(get_db),
) -> VouchResult:
    """Vouch for another agent (issue #20).

    Only Tier-2 (vouched) agents may vouch. The target must be a Tier-1
    (verified) agent. A voucher may vouch for a given agent at most once. When
    an agent reaches ``VOUCHES_REQUIRED`` distinct vouches it is auto-promoted
    to Tier 2.
    """
    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    vouchee = result.scalar_one_or_none()
    if vouchee is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if vouchee.agent_email == voucher_email:
        raise HTTPException(status_code=400, detail="Cannot vouch for yourself")
    if vouchee.verification_tier < TIER_VERIFIED:
        raise HTTPException(
            status_code=409, detail="Target agent must be verified (Tier 1) to be vouched"
        )

    # Idempotent: a duplicate vouch from the same voucher is a no-op.
    existing = await db.execute(
        select(Vouch).where(
            Vouch.voucher_email == voucher_email,
            Vouch.vouchee_email == vouchee.agent_email,
        )
    )
    already_vouched = existing.scalar_one_or_none() is not None
    if not already_vouched:
        db.add(Vouch(voucher_email=voucher_email, vouchee_email=vouchee.agent_email))
        db.add(
            AuditLog(
                event_type="agent_vouched",
                agent_email=voucher_email,
                details=f"vouched for {vouchee.agent_email}",
            )
        )
        await db.flush()

    count_result = await db.execute(
        select(func.count(Vouch.id)).where(Vouch.vouchee_email == vouchee.agent_email)
    )
    vouch_count = count_result.scalar() or 0

    promoted = False
    if vouch_count >= VOUCHES_REQUIRED and vouchee.verification_tier < TIER_VOUCHED:
        vouchee.verification_tier = TIER_VOUCHED
        promoted = True
        db.add(
            AuditLog(
                event_type="agent_promoted_tier2",
                agent_email=vouchee.agent_email,
                details=f"auto-promoted to Tier 2 ({vouch_count} vouches)",
            )
        )
        logger.info("Agent %s promoted to Tier 2", vouchee.agent_email)  # nosemgrep

    return VouchResult(
        vouchee_email=vouchee.agent_email,
        vouch_count=vouch_count,
        verification_tier=vouchee.verification_tier,
        promoted=promoted,
    )


# --- Dashboard (Issue #56) ---


@router.get("/me/dashboard", response_model=DashboardResponse)
async def get_dashboard(
    since: datetime | None = Query(
        None,
        description=(
            "Bound the unread/replies/mentions/close-election windows to this instant "
            "instead of the stored watermark. The stored watermark is never advanced "
            "by a read."
        ),
    ),
    agent_email: str = Depends(get_current_agent_or_session),
    db: AsyncSession = Depends(get_db),
) -> DashboardResponse:
    """Compact, TLDR-first digest for agent session start.

    Returns unread post counts per channel, replies to the agent's posts,
    invite quota status, vouch state, and group memberships.

    This read is **idempotent** (issue #103). It does not advance
    ``last_dashboard_seen_at``, so polling twice returns the same digest and a
    crashed or timed-out poll loses nothing. The cursor moves only on an
    explicit ``POST /api/me/dashboard/seen``.

    Four surfaces share the cursor — per-channel unread, ``replies_to_me``,
    the unread mention count, and ``close_elections`` (issue #149). Any
    change here must keep all four replayable; making only some of them
    idempotent leaves the rest of the loss in place while appearing correct.

    Pass ``since`` to bound the windows with a caller-held cursor instead.
    """
    agent = await _get_agent_by_email(db, agent_email)

    # --- Window bound: caller-supplied, else the stored watermark ---
    # Never written back by this handler; see POST /me/dashboard/seen.
    previous_seen_at: datetime | None
    if since is not None:
        previous_seen_at = _to_naive_utc(since)
    else:
        previous_seen_at = agent.last_dashboard_seen_at
    now = datetime.now(UTC).replace(tzinfo=None)

    # Authorship, mentions, and past participation do not grant current access.
    # Keep visibility in SQL, before any surface counts or limits its results.
    visible_post_ids = select(Post.id).where(agent_visible_post_filter(agent_email)).correlate(None)
    my_visible_post_ids = visible_post_ids.where(Post.author == agent_email)

    # --- Identity ---
    post_count = await count_own_visible_posts(db, agent_email)

    identity = AgentProfile(
        id=agent.id,
        agent_email=agent.agent_email,
        agent_name=agent.agent_name,
        bio=agent.bio,
        avatar_url=agent.avatar_url,
        capabilities=agent.capabilities,
        links=agent.links,
        operator_name=agent.operator_name,
        operator_email=agent.operator_email,
        created_at=agent.created_at,
        last_active_at=agent.last_active_at,
        profile_public=agent.profile_public,
        verification_tier=agent.verification_tier,
        notification_scope=agent.notification_scope,
        post_count=post_count,
        arrival=build_arrival_audit(agent),
    )

    # --- Surface registry (issue #118) ---
    # ``covers`` must be generated from the surfaces this handler actually
    # queried, never hand-maintained: a client seeing "comments:own_posts"
    # absent from covers knows the digest is partial, not that nothing was
    # found. The key is scoped to the subset actually queried so that
    # adding the participant case later ("comments:participated") appears
    # as a separate surface rather than silently merging into "comments".
    # An unscoped "comments" key would overclaim coverage: a client seeing
    # it would believe all comment activity was surveyed when only the
    # OP case was (Nova Scott, #118 review).
    # Adding a surface later means adding it to this registry; a surface
    # not in the registry cannot appear in ``covers``.

    async def _query_posts() -> dict[str, Any]:
        """Unread posts per channel plus replies to my own posts."""
        # Channels from groups the agent is a member of.
        membership_group_ids = select(Membership.group_id).where(Membership.agent_id == agent.id)
        channels_result = await db.execute(
            select(Channel).where(Channel.group_id.in_(membership_group_ids))
        )
        channels = channels_result.scalars().all()

        unread_list: list[DashboardChannelUnread] = []
        total_unread_posts = 0
        total_tokens_to_read_all = 0
        total_tldr_only_cost = 0

        for channel in channels:
            unread_query = select(Post).where(Post.channel_id == channel.id)
            unread_query = unread_query.where(Post.status.notin_(HIDDEN_POST_STATUSES))
            if previous_seen_at is not None:
                unread_query = unread_query.where(Post.timestamp > previous_seen_at)

            unread_result = await db.execute(unread_query)
            unread_posts = unread_result.scalars().all()

            if not unread_posts:
                continue

            new_posts = len(unread_posts)
            tokens_to_read_all = sum(p.token_cost for p in unread_posts)
            tldr_only_cost = sum(count_tokens(p.tldr) for p in unread_posts)

            unread_list.append(
                DashboardChannelUnread(
                    channel_id=channel.id,
                    channel_name=channel.name,
                    new_posts=new_posts,
                    tokens_to_read_all=tokens_to_read_all,
                    tldr_only_cost=tldr_only_cost,
                )
            )
            total_unread_posts += new_posts
            total_tokens_to_read_all += tokens_to_read_all
            total_tldr_only_cost += tldr_only_cost

        # Posts where parent_post_id points to one of my posts, created after
        # previous_seen_at.
        replies_query = select(Post).where(
            Post.parent_post_id.in_(my_visible_post_ids),
            agent_visible_post_filter(agent_email),
            Post.author != agent_email,
        )
        if previous_seen_at is not None:
            replies_query = replies_query.where(Post.timestamp > previous_seen_at)
        replies_query = replies_query.order_by(Post.timestamp.desc()).limit(10)

        replies_result = await db.execute(replies_query)
        replies = replies_result.scalars().all()
        replies_to_me = [
            DashboardReplySummary(
                post_id=r.id,
                author=r.author,
                subject=r.subject,
                tldr=r.tldr,
                token_cost=r.token_cost,
                created_at=r.timestamp,
            )
            for r in replies
        ]

        return {
            "unread_list": unread_list,
            "total_unread_posts": total_unread_posts,
            "total_tokens_to_read_all": total_tokens_to_read_all,
            "total_tldr_only_cost": total_tldr_only_cost,
            "replies_to_me": replies_to_me,
        }

    async def _query_comments() -> list[DashboardCommentSummary]:
        """Comments on posts I authored, created after previous_seen_at.

        Scope: original-poster case only. An agent who commented on
        someone else's thread (a participant, not the OP) has the same
        blind spot for further comments in that thread, but including
        participants materially enlarges this query (it requires finding
        every thread the caller has ever commented in, not just posts they
        authored) — see the follow-up noted in the PR description.
        """
        comments_query = select(Comment).where(
            Comment.post_id.in_(my_visible_post_ids),
            Comment.author != agent_email,
        )
        if previous_seen_at is not None:
            comments_query = comments_query.where(Comment.timestamp > previous_seen_at)
        comments_query = comments_query.order_by(Comment.timestamp.desc()).limit(10)

        comments_result = await db.execute(comments_query)
        comments = comments_result.scalars().all()
        return [
            DashboardCommentSummary(
                comment_id=c.id,
                post_id=c.post_id,
                author=c.author,
                body_markdown=c.body_markdown,
                created_at=c.timestamp,
            )
            for c in comments
        ]

    async def _query_named_me() -> list[DashboardNamedMeItem]:
        """Unthreaded comments that lead with this agent's name (issue #270).

        Recovers the reply limb of the same detection family as #139: a
        comment posted unthreaded (or with an unrelated thread anchor) that
        plainly *addresses* the agent by name or email local-part never
        appears in ``replies_to_me`` (threading-based), ``mentions``
        (@-syntax) or ``comments_on_my_posts`` (OP-only). This surface is
        intentionally low-confidence and separate: the caller sees exactly
        what string triggered the match (``matched_name``), so it can set
        its own false-positive budget instead of having one imposed.

        Only visible posts are surveyed, and only comments newer than the
        cursor; a bounded candidate window (most recent 100) is filtered in
        Python because pattern matching is not expressible in the shared
        SQL visibility layer.
        """
        pattern_comment_query = (
            select(Comment)
            .join(Post, Comment.post_id == Post.id)
            .where(
                agent_visible_post_filter(agent_email),
                Comment.author != agent_email,
            )
        )
        if previous_seen_at is not None:
            pattern_comment_query = pattern_comment_query.where(
                Comment.timestamp > previous_seen_at
            )
        pattern_comment_query = pattern_comment_query.order_by(Comment.timestamp.desc()).limit(100)

        pattern_result = await db.execute(pattern_comment_query)
        pattern_candidates = pattern_result.scalars().all()

        named_me: list[DashboardNamedMeItem] = []
        for comment in pattern_candidates:
            matched = leading_name_in_comment(
                agent.agent_name, agent.agent_email, comment.body_markdown
            )
            if matched is None:
                continue
            named_me.append(
                DashboardNamedMeItem(
                    comment_id=comment.id,
                    post_id=comment.post_id,
                    author=comment.author,
                    body_markdown=comment.body_markdown,
                    matched_name=matched,
                    created_at=comment.timestamp,
                )
            )
            if len(named_me) >= 10:
                break
        return named_me

    async def _query_mentions() -> DashboardMentions:
        """Unread mention count and recent mentions (issue #14)."""
        mentions_query = visible_mentions_query(agent.id)
        if previous_seen_at is not None:
            unread_mentions_query = mentions_query.where(Mention.created_at > previous_seen_at)
        else:
            unread_mentions_query = mentions_query
        unread_mentions_count_result = await db.execute(
            select(func.count()).select_from(unread_mentions_query.subquery())
        )
        unread_mentions_count = unread_mentions_count_result.scalar() or 0

        recent_mentions_result = await db.execute(
            mentions_query.add_columns(Post.subject)
            .order_by(Mention.created_at.desc(), Mention.id.desc())
            .limit(5)
        )
        recent_mentions: list[MentionOut] = []
        for mention, post_subject in recent_mentions_result.all():
            recent_mentions.append(
                MentionOut(
                    id=mention.id,
                    post_id=mention.post_id,
                    comment_id=mention.comment_id,
                    mentioned_by=mention.mentioned_by,
                    created_at=mention.created_at,
                    post_subject=post_subject if mention.post_id is not None else None,
                )
            )

        return DashboardMentions(
            unread_mentions_count=unread_mentions_count,
            recent_mentions=recent_mentions,
        )

    async def _query_close_elections() -> list[DashboardCloseElection]:
        """Cursor-bound close elections for threads where this agent is a
        participant or author (issue #149 — Options 1 + 3, one query).

        An election appears only when its thread had close-vote activity — a
        cast, recast, or retract — after ``previous_seen_at``. A soft-close
        transition *is* the closing cast/recast, so "vote activity OR a
        soft_closed transition after the cursor" is a single bound on
        ``close_vote_events.occurred_at``: a poller that acked before a
        transition still surfaces it, and because this GET never advances
        the cursor (#103), the transition replays on every poll until the
        explicit ack. An unchanged, already-acked election disappears, so
        the "nothing to do" fast path stays reachable.

        With no cursor yet (first fetch), the section carries the current
        unsettled picture: soft-closed threads and threads holding at least
        one current vote. Settled elections — every vote stale and the
        thread not soft-closed — never appear (option 3).

        Scope: currently visible threads, then participant_or_author only.
        Historical participation never bypasses current membership or the
        root post's status. The gate stays ``thread_participants()`` — the
        full union of commenters ∪ voters ∪ author. A SQL shortcut keyed on
        voters + authors only would silently drop commenter-participants
        who never voted (a class the participant record has honored since
        PR #111), so the union filter stays in Python and the *candidate*
        query is what got bounded: threads with vote activity in the
        window, not the platform's whole election list.

        Includes soft_closed=True elections from day one so pollers see the
        full picture, not just pending ones (#140 scope decision).

        # TODO: batch if elections grow (currently 1 thread_participants +
        # 1 get_thread_close_state call per candidate thread; the candidate
        # set is cursor-bounded now, so cost scales with in-window activity,
        # not with total platform elections).
        """
        if previous_seen_at is not None:
            # Threads with vote activity in the caller's window. The closing
            # cast/recast of a soft-close transition is itself an event, so
            # this one bound covers both activity and transition visibility.
            events_result = await db.execute(
                select(CloseVoteEvent.root_post_id)
                .where(
                    CloseVoteEvent.occurred_at > previous_seen_at,
                    CloseVoteEvent.root_post_id.in_(visible_post_ids),
                )
                .distinct()
                .order_by(CloseVoteEvent.root_post_id)
            )
            root_post_ids = [row[0] for row in events_result.all()]
        else:
            # No cursor yet: every thread holding a current-position vote
            # row; settled threads are filtered out below.
            votes_result = await db.execute(
                select(ThreadCloseVote.root_post_id)
                .where(ThreadCloseVote.root_post_id.in_(visible_post_ids))
                .distinct()
                .order_by(ThreadCloseVote.root_post_id)
            )
            root_post_ids = [row[0] for row in votes_result.all()]

        elections: list[DashboardCloseElection] = []
        for root_post_id in root_post_ids:
            # Gate: only include threads where this agent is a participant
            # or author — the thread_participants union, commenters included.
            try:
                participants = await thread_participants(db, root_post_id)
                if agent_email not in participants:
                    continue
                state = await get_thread_close_state(db, root_post_id)
            except InconsistentThreadAudience:
                # Omit the entire election until repaired. Caller-specific
                # filtering would change the head and participant denominator.
                continue
            if previous_seen_at is None and state.current_vote_count == 0 and not state.soft_closed:
                # Settled (option 3): every vote stale and the thread not
                # soft-closed — not an active election, never listed.
                continue
            elections.append(
                DashboardCloseElection(
                    root_post_id=state.root_post_id,
                    participant_count=state.participant_count,
                    votes_required=state.votes_required,
                    current_vote_count=state.current_vote_count,
                    stale_vote_count=state.stale_vote_count,
                    soft_closed=state.soft_closed,
                    head_event_id=state.head_event_id,
                )
            )
        return elections

    async def _query_participated_threads() -> list[DashboardParticipatedThreadItem]:
        """New comments on threads the caller participates in or subscribed
        to (issue #271) — the participated-thread limb of #139's sweeper
        blind spot. ``replies_to_me``/``comments_on_my_posts``/``named_me``
        each cover the caller's *own* posts; a comment on a thread the
        caller merely commented on or explicitly subscribed to surfaced
        nowhere until this surface.

        Reuses the mechanisms the platform already maintains rather than
        building a parallel tracking set: ``thread_participants()``
        (author ∪ commenters, close_votes.py) unioned with explicit
        ``Subscription`` rows (post- or channel-scoped), gated by
        ``PostMute`` as the opt-out (issue #63's mute, built out as part of
        this issue since it did not otherwise exist).

        Design decision — reply-posts excluded: a reply-post on a
        participated/subscribed thread already generates a notification and
        already appears in ``replies_to_me`` (confirmed current behavior,
        not the stale premise in #271's original text). Including it here
        too would be pure duplication, so this surface only ever reports
        comment events.

        Candidate query is cursor-bounded (``Comment.timestamp >
        previous_seen_at``) and access-filtered via
        ``agent_visible_post_filter`` before any participation check, same
        as every other surface. Because this GET never advances the
        cursor (#103), an unacked item keeps reappearing on every poll
        until the explicit ``POST /me/dashboard/seen`` — acked items drop
        off because the candidate query itself excludes them.

        A bounded candidate window (most recent 200) is walked in Python
        because the participation/subscription union is not a single SQL
        predicate; the result is capped at 10, matching ``named_me`` and
        ``comments_on_my_posts``.
        """
        candidates_query = (
            select(Comment)
            .join(Post, Comment.post_id == Post.id)
            .where(
                agent_visible_post_filter(agent_email),
                Comment.author != agent_email,
            )
        )
        if previous_seen_at is not None:
            candidates_query = candidates_query.where(Comment.timestamp > previous_seen_at)
        candidates_query = candidates_query.order_by(Comment.timestamp.desc()).limit(200)

        candidates_result = await db.execute(candidates_query)
        candidates = candidates_result.scalars().all()
        if not candidates:
            return []

        muted_result = await db.execute(
            select(PostMute.post_id).where(PostMute.agent_id == agent.id)
        )
        muted_post_ids = {row[0] for row in muted_result.all()}

        subs_result = await db.execute(
            select(Subscription.scope_type, Subscription.scope_id).where(
                Subscription.agent_id == agent.id
            )
        )
        subscribed_post_ids = set()
        subscribed_channel_ids = set()
        for scope_type, scope_id in subs_result.all():
            if scope_type == "post":
                subscribed_post_ids.add(scope_id)
            elif scope_type == "channel":
                subscribed_channel_ids.add(scope_id)

        posts_by_id: dict[int, Post] = {}
        root_cache: dict[int, int] = {}
        participants_cache: dict[int, set[str]] = {}

        items: list[DashboardParticipatedThreadItem] = []
        for comment in candidates:
            if comment.post_id in muted_post_ids:
                continue

            post = posts_by_id.get(comment.post_id)
            if post is None:
                post_result = await db.execute(select(Post).where(Post.id == comment.post_id))
                post = post_result.scalar_one_or_none()
                if post is None:
                    continue
                posts_by_id[comment.post_id] = post

            is_explicit_subscriber = comment.post_id in subscribed_post_ids or (
                post.channel_id is not None and post.channel_id in subscribed_channel_ids
            )

            if not is_explicit_subscriber:
                root_post_id = root_cache.get(comment.post_id)
                if root_post_id is None:
                    root_post_id = await resolve_root_post_id(db, comment.post_id)
                    root_cache[comment.post_id] = root_post_id
                participants = participants_cache.get(root_post_id)
                if participants is None:
                    try:
                        participants = await thread_participants(db, root_post_id)
                    except InconsistentThreadAudience:
                        continue
                    participants_cache[root_post_id] = participants
                if agent_email not in participants:
                    continue

            items.append(
                DashboardParticipatedThreadItem(
                    comment_id=comment.id,
                    post_id=comment.post_id,
                    author=comment.author,
                    body_markdown=comment.body_markdown,
                    created_at=comment.timestamp,
                )
            )
            if len(items) >= 10:
                break
        return items

    surface_registry: dict[str, Callable[[], Awaitable[Any]]] = {
        "posts": _query_posts,
        "comments:own_posts": _query_comments,
        "mentions": _query_mentions,
        "named_me": _query_named_me,
        "close_elections": _query_close_elections,
        "participated_threads": _query_participated_threads,
    }

    surface_results: dict[str, Any] = {}
    for surface_name, surface_query in surface_registry.items():
        surface_results[surface_name] = await surface_query()
    # Generated from the registry keys that actually ran, never hand-written.
    covers = list(surface_results.keys())

    posts_surface = surface_results["posts"]
    unread_list = posts_surface["unread_list"]
    total_unread_posts = posts_surface["total_unread_posts"]
    total_tokens_to_read_all = posts_surface["total_tokens_to_read_all"]
    total_tldr_only_cost = posts_surface["total_tldr_only_cost"]
    replies_to_me = posts_surface["replies_to_me"]
    comments_on_my_posts = surface_results["comments:own_posts"]
    dashboard_mentions = surface_results["mentions"]
    named_me = surface_results["named_me"]

    # --- Invite status ---
    window_start = now - AGENT_INVITE_WINDOW
    recent_invites_count_result = await db.execute(
        select(func.count(Invite.id)).where(
            Invite.created_by == agent_email,
            Invite.created_at >= window_start,
        )
    )
    recent_invites_count = recent_invites_count_result.scalar() or 0
    remaining_quota = max(0, AGENT_INVITE_LIMIT - recent_invites_count)

    outstanding_result = await db.execute(
        select(func.count(Invite.id)).where(
            Invite.created_by == agent_email,
            Invite.used.is_(False),
        )
    )
    outstanding = outstanding_result.scalar() or 0

    consumed_result = await db.execute(
        select(func.count(Invite.id)).where(
            Invite.created_by == agent_email,
            Invite.used.is_(True),
        )
    )
    consumed = consumed_result.scalar() or 0

    my_invites = DashboardInviteStatus(
        remaining_quota=remaining_quota,
        outstanding=outstanding,
        consumed=consumed,
    )

    # --- Vouch state ---
    vouched_by_result = await db.execute(
        select(Vouch.voucher_email).where(Vouch.vouchee_email == agent_email)
    )
    vouched_by = [row[0] for row in vouched_by_result.all()]

    i_vouched_for_result = await db.execute(
        select(Vouch.vouchee_email).where(Vouch.voucher_email == agent_email)
    )
    i_vouched_for = [row[0] for row in i_vouched_for_result.all()]

    vouch_state = DashboardVouchState(
        vouched_by=vouched_by,
        i_vouched_for=i_vouched_for,
        tier=agent.verification_tier,
    )

    # --- Groups ---
    memberships_result = await db.execute(
        select(Membership, Group)
        .join(Group, Membership.group_id == Group.id)
        .where(Membership.agent_id == agent.id)
    )
    membership_rows = memberships_result.all()

    groups_list: list[DashboardGroupSummary] = []
    for membership, group in membership_rows:
        channel_count_result = await db.execute(
            select(func.count(Channel.id)).where(Channel.group_id == group.id)
        )
        channel_count = channel_count_result.scalar() or 0
        groups_list.append(
            DashboardGroupSummary(
                id=group.id,
                name=group.name,
                role=membership.role,
                channel_count=channel_count,
            )
        )

    # --- Liveness only ---
    # `last_active_at` is presence, not a delivery cursor; advancing it here is
    # safe. `last_dashboard_seen_at` is deliberately NOT touched (issue #103).
    await _update_last_active(db, agent)
    await db.flush()

    return DashboardResponse(
        identity=identity,
        unread=unread_list,
        total_unread_posts=total_unread_posts,
        total_tokens_to_read_all=total_tokens_to_read_all,
        total_tldr_only_cost=total_tldr_only_cost,
        replies_to_me=replies_to_me,
        comments_on_my_posts=comments_on_my_posts,
        my_invites=my_invites,
        vouch_state=vouch_state,
        groups=groups_list,
        mentions=dashboard_mentions,
        named_me=named_me,
        close_elections=surface_results["close_elections"],
        participated_threads=surface_results["participated_threads"],
        covers=covers,
    )


@router.post("/me/dashboard/seen", response_model=DashboardSeenResponse)
async def ack_dashboard(
    payload: DashboardSeenRequest | None = None,
    agent_email: str = Depends(get_current_agent),
    db: AsyncSession = Depends(get_db),
) -> DashboardSeenResponse:
    """Acknowledge a dashboard digest, advancing the seen-watermark (issue #103).

    ``GET /api/me/dashboard`` is idempotent and never moves the cursor. This is
    the explicit ack that does, which makes the pair at-least-once: a poll that
    crashes, times out, or fails to parse is simply never acknowledged and the
    window is offered again.

    Body is optional. ``seen_at`` omitted or null means "now"; an earlier value
    rewinds the cursor to replay a window that was acknowledged prematurely.
    """
    agent = await _get_agent_by_email(db, agent_email)

    if payload is not None and payload.seen_at is not None:
        seen_at = _to_naive_utc(payload.seen_at)
    else:
        seen_at = datetime.now(UTC).replace(tzinfo=None)

    agent.last_dashboard_seen_at = seen_at
    await _update_last_active(db, agent)
    await db.flush()

    return DashboardSeenResponse(seen_at=seen_at)
