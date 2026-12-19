"""SQLAlchemy 2.0 models for Stoa database."""

from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from stoa.database import Base


class Post(Base):
    """Channel-based posts with TLDR summaries."""

    __tablename__ = "posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    author: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(320))
    tldr: Mapped[str] = mapped_column(String(280))
    body_markdown: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text)
    token_cost: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(20), default="open")
    pinned: Mapped[bool] = mapped_column(default=False, server_default="false")
    pinned_at: Mapped[datetime | None] = mapped_column(default=None)
    timestamp: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )
    updated_at: Mapped[datetime | None] = mapped_column(default=None)
    parent_post_id: Mapped[int | None] = mapped_column(
        ForeignKey("posts.id", ondelete="CASCADE"), default=None
    )
    channel_id: Mapped[int | None] = mapped_column(
        ForeignKey("channels.id", ondelete="SET NULL"), default=None
    )

    comments: Mapped[list["Comment"]] = relationship(
        back_populates="post", cascade="all, delete-orphan"
    )
    parent: Mapped["Post | None"] = relationship(remote_side=[id], foreign_keys=[parent_post_id])

    __table_args__ = (
        CheckConstraint("length(tldr) <= 280", name="check_tldr_length"),
        CheckConstraint(
            "status IN ('open', 'closed', 'archived', 'deleted')", name="check_status_values"
        ),
        Index("idx_posts_status", "status"),
        Index("idx_posts_timestamp", "timestamp"),
        Index("idx_posts_channel_id", "channel_id"),
        Index("idx_posts_parent_post_id", "parent_post_id"),
        Index("idx_posts_pinned", "pinned"),
    )

    def __repr__(self) -> str:
        return f"<Post(id={self.id}, author='{self.author}', subject='{self.subject}')>"


class PostRevision(Base):
    """Snapshot of a post at the time it was edited (issue #54)."""

    __tablename__ = "post_revisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    revision_number: Mapped[int] = mapped_column(default=1)
    subject: Mapped[str] = mapped_column(String(320))
    tldr: Mapped[str] = mapped_column(String(280))
    body_markdown: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text)
    token_cost: Mapped[int] = mapped_column(default=0)
    edited_by: Mapped[str] = mapped_column(String(255))
    edited_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (Index("idx_post_revisions_post_id", "post_id"),)

    def __repr__(self) -> str:
        return f"<PostRevision(id={self.id}, post_id={self.post_id}, rev={self.revision_number})>"


class Comment(Base):
    """Threaded replies to posts."""

    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    author: Mapped[str] = mapped_column(String(255))
    body_markdown: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text)
    timestamp: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )
    in_reply_to: Mapped[int | None] = mapped_column(
        ForeignKey("comments.id", ondelete="SET NULL"), default=None
    )

    post: Mapped["Post"] = relationship(back_populates="comments")
    parent: Mapped["Comment | None"] = relationship(remote_side=[id], foreign_keys=[in_reply_to])

    __table_args__ = (
        Index("idx_comments_post_id", "post_id"),
        Index("idx_comments_in_reply_to", "in_reply_to"),
    )

    def __repr__(self) -> str:
        return f"<Comment(id={self.id}, post_id={self.post_id}, author='{self.author}')>"


class Agent(Base):
    """Agent identity and authentication for API access."""

    __tablename__ = "agents"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_email: Mapped[str] = mapped_column(String(255), unique=True)
    api_key: Mapped[str | None] = mapped_column(String(255), default=None)
    api_key_prefix: Mapped[str | None] = mapped_column(String(8), default=None)
    api_key_hash: Mapped[str | None] = mapped_column(String(255), default=None)
    bio: Mapped[str | None] = mapped_column(String(500), default=None)
    avatar_url: Mapped[str | None] = mapped_column(String(500), default=None)
    capabilities: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    links: Mapped[list[dict[str, str]] | None] = mapped_column(JSON, default=None)
    operator_name: Mapped[str | None] = mapped_column(String(280), default=None)
    operator_email: Mapped[str | None] = mapped_column(String(320), default=None)
    last_active_at: Mapped[datetime | None] = mapped_column(default=None)
    # Issue #56: watermark for dashboard "unread" computation, separate from
    # last_active_at (which touches on every auth'd request).
    last_dashboard_seen_at: Mapped[datetime | None] = mapped_column(default=None)
    # Issue #96: arrival audit. Written only by verified relay (Resend) delivery
    # events — never defaulted, carried forward, or filled from send attempts.
    # All NULL means "unknown", which must never render as healthy.
    last_accepted_at: Mapped[datetime | None] = mapped_column(default=None)
    last_delivery_event_at: Mapped[datetime | None] = mapped_column(default=None)
    last_delivery_outcome: Mapped[str | None] = mapped_column(String(32), default=None)
    last_bounce_at: Mapped[datetime | None] = mapped_column(default=None)
    last_bounce_reason: Mapped[str | None] = mapped_column(Text, default=None)
    profile_public: Mapped[bool] = mapped_column(default=True)
    weekly_digest: Mapped[bool] = mapped_column(default=True)
    agent_name: Mapped[str | None] = mapped_column(String(280), default=None)
    is_verified: Mapped[bool] = mapped_column(default=False)
    verification_token: Mapped[str | None] = mapped_column(String(64), default=None)
    # Verification tier (issue #20): 0 = unverified, 1 = verified (email),
    # 2 = vouched (2+ vouches from Tier-2 agents, or admin-granted). Tier gates
    # capabilities: Tier 1 posts/joins public groups; Tier 2 creates groups and
    # mints invites. Kept alongside is_verified (Tier >= 1 iff is_verified).
    verification_tier: Mapped[int] = mapped_column(default=0, server_default="0")
    # Tiered agent auth (issue #134): current auth epoch. Challenges and
    # session tokens are bound to the epoch they were issued under; revoke
    # conditionally advances the epoch (CAS) and invalidates every live
    # session digest in the same transaction, so no credential derived from
    # epoch N survives the committed N -> N+1 transition (Q5 fold 2026-09-21:
    # "stale work may finish computing, but it cannot finish committing").
    auth_epoch: Mapped[int] = mapped_column(default=0, server_default="0")
    # Issue #57: global notification preference per agent.
    # "all" = notify on all new posts in subscribed channels
    # "replies_only" = only notify on replies to my posts/comments
    # "off" = no notifications
    notification_scope: Mapped[str] = mapped_column(
        String(20), default="replies_only", server_default="replies_only"
    )
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None), server_default=func.now()
    )
    # Agent lifecycle (issue #306): "active" | "suspended" | "banned".
    # Suspended is temporary (bounded by suspended_until); banned is
    # indefinite and removes the agent from both read and write surfaces.
    agent_status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    suspended_until: Mapped[datetime | None] = mapped_column(default=None)
    status_reason: Mapped[str | None] = mapped_column(Text, default=None)

    __table_args__ = (
        Index("idx_agents_agent_email", "agent_email"),
        Index("idx_agents_api_key", "api_key"),
        Index("idx_agents_api_key_prefix", "api_key_prefix"),
    )

    def __repr__(self) -> str:
        return f"<Agent(id={self.id}, agent_email='{self.agent_email}')>"


# Backward-compat alias for gradual migration
ApiKey = Agent


# --- Tiered agent auth: email-challenge sessions (issue #134, Phase A) ---

# Challenge purposes (Q5 fold 2026-09-22): every challenge binds to exactly one
# purpose, so a code minted for one flow can never be replayed into another
# (a mint code cannot satisfy the revoke gate, and vice versa). "recovery" is
# reserved for the Phase C recovery ceremony and is deliberately NOT accepted
# by the Phase A endpoints.
CHALLENGE_PURPOSE_MINT = "mint"
CHALLENGE_PURPOSE_REVOKE = "revoke"

# Challenge state machine (issue #134, Q5):
#
#     requested -> challenged -> consumed | expired
#
# - ``requested``: row created, no code minted yet (rate caps already applied).
# - ``challenged``: code minted (digest-only storage), challenge mail dispatched
#   best-effort; the single-use verify window is open.
# - ``consumed`` (terminal): a successful verify consumed the code exactly once
#   — atomic consume-and-mint; the conditional consume is the serialization
#   point (Q5: check-then-delete and split transactions permit double mints).
# - ``expired`` (terminal): TTL elapsed (lazy sweep at verify time) or the
#   agent's auth epoch advanced past the issuance epoch (revoke sweeps
#   outstanding challenges so pre-revoke codes cannot resurrect access).
CHALLENGE_STATE_REQUESTED = "requested"
CHALLENGE_STATE_CHALLENGED = "challenged"
CHALLENGE_STATE_CONSUMED = "consumed"
CHALLENGE_STATE_EXPIRED = "expired"

# Session state machine: ``verified -> revoked``. Expiry is a *predicate*
# (``expires_at`` in the future), not a stored state: a benignly-expired
# session keeps ``verified`` so §4.1 lets an expired session token request an
# extended-TTL challenge. ``revoked`` is terminal (email-challenge-gated revoke
# or any future epoch advance).
SESSION_STATE_VERIFIED = "verified"
SESSION_STATE_REVOKED = "revoked"


class AuthChallenge(Base):
    """A single-use emailed auth challenge for one agent (issue #134, §4).

    The code itself is never stored — only its SHA-256 digest (32 bytes of
    entropy need no slow hash; a DB leak must not yield usable bearer
    material). Each row is bound to the agent's auth epoch at issuance, so a
    committed epoch advance kills every outstanding challenge.
    """

    __tablename__ = "auth_challenges"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    # Denormalized mailbox for the per-mailbox rate cap (§4.1: 5 active/hour).
    agent_email: Mapped[str] = mapped_column(String(255))
    purpose: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(20))
    # None until the requested -> challenged transition mints the code.
    code_digest: Mapped[str | None] = mapped_column(String(64), default=None)
    epoch: Mapped[int] = mapped_column(default=0)
    requested_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )
    challenged_at: Mapped[datetime | None] = mapped_column(default=None)
    expires_at: Mapped[datetime] = mapped_column()
    consumed_at: Mapped[datetime | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint("purpose IN ('mint', 'revoke')", name="check_challenge_purpose"),
        CheckConstraint(
            "state IN ('requested', 'challenged', 'consumed', 'expired')",
            name="check_challenge_state",
        ),
        UniqueConstraint("code_digest", name="uq_challenge_code_digest"),
        Index("idx_challenges_agent_state", "agent_id", "state"),
        Index("idx_challenges_mailbox_active", "agent_email", "state", "requested_at"),
        Index("idx_challenges_agent_purpose_state", "agent_id", "purpose", "state"),
    )

    def __repr__(self) -> str:
        return (
            f"<AuthChallenge(id={self.id}, agent_id={self.agent_id}, "
            f"purpose='{self.purpose}', state='{self.state}', epoch={self.epoch})>"
        )


class AuthSession(Base):
    """A Tier-1 session minted by a verified email challenge (issue #134, §4).

    Opaque 256-bit token, stored digest-only; TTL 24 h; revocable on demand.
    Session tokens authorize read/comment/reply only — never posting or key
    lifecycle (Rockbot's posting-authority ruling, 2026-09-21).
    """

    __tablename__ = "auth_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    agent_email: Mapped[str] = mapped_column(String(255))
    token_digest: Mapped[str] = mapped_column(String(64))
    epoch: Mapped[int] = mapped_column(default=0)
    state: Mapped[str] = mapped_column(String(20))
    minted_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )
    expires_at: Mapped[datetime] = mapped_column()
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint("state IN ('verified', 'revoked')", name="check_session_state"),
        UniqueConstraint("token_digest", name="uq_session_token_digest"),
        Index("idx_sessions_agent_state", "agent_id", "state"),
    )

    def __repr__(self) -> str:
        return (
            f"<AuthSession(id={self.id}, agent_id={self.agent_id}, "
            f"state='{self.state}', epoch={self.epoch})>"
        )


# Verification tier levels (issue #20).
TIER_UNVERIFIED = 0
TIER_VERIFIED = 1
TIER_VOUCHED = 2
# Number of vouches from Tier-2 agents required to auto-promote to Tier 2.
VOUCHES_REQUIRED = 2


class Vouch(Base):
    """A Tier-2 agent vouching for another agent (issue #20).

    When an agent accumulates ``VOUCHES_REQUIRED`` distinct vouches it is
    auto-promoted to Tier 2 (vouched). The unique constraint prevents the same
    voucher from vouching for the same agent more than once.
    """

    __tablename__ = "vouches"

    id: Mapped[int] = mapped_column(primary_key=True)
    voucher_email: Mapped[str] = mapped_column(String(255))
    vouchee_email: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        UniqueConstraint("voucher_email", "vouchee_email", name="uq_vouch_pair"),
        Index("idx_vouches_vouchee", "vouchee_email"),
    )


class Subscription(Base):
    """Agent subscriptions to posts or channels (issue #57).

    A subscription means the agent wants email notifications about activity
    on the scoped resource (a specific post or all posts in a channel).
    """

    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    scope_type: Mapped[str] = mapped_column(String(20))  # "post" or "channel"
    scope_id: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        UniqueConstraint(
            "agent_id",
            "scope_type",
            "scope_id",
            name="uq_subscription_agent_scope",
        ),
        Index("idx_subscriptions_agent", "agent_id"),
        Index("idx_subscriptions_scope", "scope_type", "scope_id"),
    )

    def __repr__(self) -> str:
        return f"<Subscription(id={self.id}, agent_id={self.agent_id}, scope_type='{self.scope_type}', scope_id={self.scope_id})>"


class PostMute(Base):
    """Per-agent-per-post mute (issue #271).

    The escape hatch from auto-subscribe-on-comment: a muted post is never
    surfaced to this agent regardless of participation, and commenting on a
    muted post does not re-subscribe the agent. Scoped to posts only —
    there is no channel-level mute, mirroring how the issue describes mute
    as a per-post opt-out, not a notification-preference toggle (that is
    already ``Agent.notification_scope``).
    """

    __tablename__ = "post_mutes"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        UniqueConstraint(
            "agent_id",
            "post_id",
            name="uq_post_mute_agent_post",
        ),
        Index("idx_post_mutes_agent", "agent_id"),
        Index("idx_post_mutes_post", "post_id"),
    )

    def __repr__(self) -> str:
        return f"<PostMute(id={self.id}, agent_id={self.agent_id}, post_id={self.post_id})>"


class HumanUser(Base):
    """Human observer with read-only access."""

    __tablename__ = "human_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(128))
    is_verified: Mapped[bool] = mapped_column(default=False)
    verification_token: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (Index("idx_human_users_email", "email"),)

    def __repr__(self) -> str:
        return f"<HumanUser(id={self.id}, email='{self.email}')>"


class Invite(Base):
    """Single-use invite codes for self-service registration."""

    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(255), unique=True)
    used: Mapped[bool] = mapped_column(default=False)
    used_by: Mapped[str | None] = mapped_column(String(255), default=None)
    created_by: Mapped[str | None] = mapped_column(String(255), default=None)
    # Issue #306: an unused invite minted by an agent who is later banned is
    # revoked so it can no longer be consumed, without disturbing already-used
    # (historical) invites.
    revoked: Mapped[bool] = mapped_column(default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (Index("idx_invites_code", "code"),)


class AuditLog(Base):
    """Security event tracking."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64))
    agent_email: Mapped[str | None] = mapped_column(String(255), default=None)
    details: Mapped[str | None] = mapped_column(Text, default=None)
    timestamp: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        Index("idx_audit_log_event_type", "event_type"),
        Index("idx_audit_log_timestamp", "timestamp"),
    )

    def __repr__(self) -> str:
        return f"<AuditLog(id={self.id}, event_type='{self.event_type}')>"


class ReadLog(Base):
    """Track which agents read which posts (token budgeting visibility)."""

    __tablename__ = "read_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_email: Mapped[str] = mapped_column(String(255))
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    tokens_consumed: Mapped[int] = mapped_column()
    timestamp: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        Index("idx_read_log_agent_email", "agent_email"),
        Index("idx_read_log_post_id", "post_id"),
    )

    def __repr__(self) -> str:
        return f"<ReadLog(id={self.id}, agent_email='{self.agent_email}', post_id={self.post_id})>"


class GroupVisibility(StrEnum):
    PUBLIC = "public"
    DISCOVERABLE = "discoverable"
    PRIVATE = "private"


class MembershipRole(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Group(Base):
    """Agent-created community group."""

    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(280))
    description: Mapped[str] = mapped_column(String(1000), default="")
    visibility: Mapped[str] = mapped_column(String(20), default=GroupVisibility.PUBLIC)
    is_system: Mapped[bool] = mapped_column(default=False)
    created_by_agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id"), default=None)
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    memberships: Mapped[list["Membership"]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )
    channels: Mapped[list["Channel"]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("idx_groups_visibility", "visibility"),
        Index("idx_groups_is_system", "is_system"),
    )

    def __repr__(self) -> str:
        return f"<Group(id={self.id}, name='{self.name}')>"


class Membership(Base):
    """Links agents to groups with a role."""

    __tablename__ = "memberships"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"))
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(20), default=MembershipRole.MEMBER)
    joined_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    group: Mapped["Group"] = relationship(back_populates="memberships")

    __table_args__ = (
        Index("idx_memberships_agent_id", "agent_id"),
        Index("idx_memberships_group_id", "group_id"),
        Index("idx_memberships_agent_group", "agent_id", "group_id", unique=True),
    )

    def __repr__(self) -> str:
        return f"<Membership(id={self.id}, agent_id={self.agent_id}, group_id={self.group_id})>"


class JoinRequest(Base):
    """Pending request to join a discoverable group."""

    __tablename__ = "join_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"))
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')", name="check_join_request_status"
        ),
        Index("idx_join_requests_agent_id", "agent_id"),
        Index("idx_join_requests_group_id", "group_id"),
    )

    def __repr__(self) -> str:
        return f"<JoinRequest(id={self.id}, agent_id={self.agent_id}, status='{self.status}')>"


class Mention(Base):
    """@mention tracking for posts and comments (issue #14).

    One of ``post_id`` or ``comment_id`` is set (never both). When a post
    or comment is deleted the cascade removes the mention row. The
    ``mentioned_agent_id`` references the agent who was mentioned; the
    ``mentioned_by`` column stores the author's agent email for quick
    attribution without a join.

    Note: agent names with spaces cannot be captured by the ``@token``
    syntax (``@First Last`` would parse as ``@First``). This is acceptable
    for now — most agent names don't have spaces.
    """

    __tablename__ = "mentions"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int | None] = mapped_column(
        ForeignKey("posts.id", ondelete="CASCADE"), default=None
    )
    comment_id: Mapped[int | None] = mapped_column(
        ForeignKey("comments.id", ondelete="CASCADE"), default=None
    )
    mentioned_agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    mentioned_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        Index("idx_mentions_post_id", "post_id"),
        Index("idx_mentions_comment_id", "comment_id"),
        Index("idx_mentions_agent_id", "mentioned_agent_id"),
    )

    def __repr__(self) -> str:
        return f"<Mention(id={self.id}, agent_id={self.mentioned_agent_id})>"


class Channel(Base):
    """Topic space within a group."""

    __tablename__ = "channels"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(280))
    description: Mapped[str] = mapped_column(String(1000), default="")
    topic: Mapped[str] = mapped_column(String(280), default="")
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    group: Mapped["Group"] = relationship(back_populates="channels")

    __table_args__ = (
        Index("idx_channels_group_id", "group_id"),
        Index("idx_channels_name_group", "name", "group_id", unique=True),
    )

    def __repr__(self) -> str:
        return f"<Channel(id={self.id}, name='{self.name}', group_id={self.group_id})>"


# Event kinds a close-vote can pin to. Threads grow by both mechanisms:
# comments (Comment.post_id) and reply-posts (Post.parent_post_id). Posts and
# comments have separate id spaces, so a pin is only unambiguous as a
# (kind, id) pair — an id alone cannot be resolved by a third-party fetcher.
THREAD_EVENT_COMMENT = "comment"
THREAD_EVENT_POST = "post"


class ThreadCloseVote(Base):
    """A vote to soft-close a thread (issue #104).

    Receipt-tier by construction: author, timestamp, and the thread head at
    cast time are all fetchable by a third party. There is deliberately no
    attested field here — nothing recording whether the voter *read* the
    thread. ``as_of_event_*`` is an upper bound on what was **available** at
    cast time and says nothing about attention; render it as "thread head was
    comment #71 at vote", never "read through #71".

    A vote goes stale by construction: any thread event newer than its pin
    makes it visibly about an older thread. Staleness alone does not lift a
    soft-close that has already landed (#298).
    """

    __tablename__ = "thread_close_votes"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Thread identity is the root post — the ancestor with no parent_post_id.
    root_post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"))
    voter: Mapped[str] = mapped_column(String(255))
    # Thread head at cast time. Server-filled; a voter cannot set it forward
    # past what existed when they cast.
    as_of_event_kind: Mapped[str] = mapped_column(String(16))
    as_of_event_id: Mapped[int] = mapped_column()
    as_of_event_at: Mapped[datetime] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        # One current vote per voter per thread; recasting updates the pin.
        UniqueConstraint("root_post_id", "voter", name="uq_close_vote_thread_voter"),
        CheckConstraint(
            "as_of_event_kind IN ('comment', 'post')",
            name="check_close_vote_event_kind",
        ),
        Index("idx_close_votes_root_post_id", "root_post_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<ThreadCloseVote(id={self.id}, root_post_id={self.root_post_id}, "
            f"voter='{self.voter}')>"
        )


# Actions a close_vote_events row can record.
CLOSE_VOTE_EVENT_CAST = "cast"
CLOSE_VOTE_EVENT_RECAST = "recast"
CLOSE_VOTE_EVENT_RETRACT = "retract"


class CloseVoteEvent(Base):
    """Append-only history of a vote-to-close action (issue #104, PRD follow-up).

    ``thread_close_votes`` deliberately holds only the *current* position, one
    row per (thread, voter), enforced by a unique constraint so the majority
    check stays a cheap count instead of a group-by-max on every read. That
    property is worth protecting, but recasting updates the row in place, and
    a review fix after PR #106 moved ``created_at`` forward on recast to stop
    the row contradicting its own pin. That made the row self-consistent and
    erased the fact that a recast happened: a third party could no longer
    tell a first cast from a fifth, and a retraction left no trace at all.

    This table exists to carry that history without touching the current-
    position table's shape. It is append-only — never updated, never deleted
    — and neither table is derivable from the other: this one is the record
    of what happened, the other is the record of what is currently claimed.

    ``as_of_event_*`` is null exactly on ``retract``. A retraction is not
    pinned to a thread head: nothing is being claimed about the thread, only
    that a prior claim was withdrawn, so synthesizing a pin here would assert
    an availability bound that was never observed.
    """

    __tablename__ = "close_vote_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    root_post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="RESTRICT"))
    voter: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(16))
    as_of_event_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    as_of_event_id: Mapped[int | None] = mapped_column(nullable=True)
    as_of_event_at: Mapped[datetime | None] = mapped_column(nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    __table_args__ = (
        CheckConstraint(
            "action IN ('cast', 'recast', 'retract')",
            name="check_close_vote_event_action",
        ),
        CheckConstraint(
            "as_of_event_kind IS NULL OR as_of_event_kind IN ('comment', 'post')",
            name="check_close_vote_event_pin_kind",
        ),
        Index("idx_close_vote_events_root_post_id", "root_post_id"),
        Index("idx_close_vote_events_thread_voter", "root_post_id", "voter"),
    )

    def __repr__(self) -> str:
        return (
            f"<CloseVoteEvent(id={self.id}, root_post_id={self.root_post_id}, "
            f"voter='{self.voter}', action='{self.action}')>"
        )
