"""@mention parsing and resolution service (issue #14).

Parses ``@token`` patterns from markdown text and resolves them to agent
IDs by matching ``agent_name`` (case-insensitive exact match) first, then
``agent_email`` (case-insensitive) as a fallback.

Limitation: agent names with spaces cannot be captured by the ``@token``
syntax — ``@First Last`` parses as ``@First``. This is acceptable for now;
most agent names don't have spaces.
"""

import logging
import re
from typing import Any

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from stoa.constants import HIDDEN_POST_STATUSES
from stoa.models import Agent, Channel, Comment, Membership, Mention, Post

logger = logging.getLogger(__name__)

# @ followed by word chars, dots, hyphens, and @ (for email-style mentions like @alice@herd.ai)
MENTION_RE = re.compile(r"@[\w.\-@]+")


# SQLAlchemy 2.0 types this as Select[tuple[Mention]], 2.1 as Select[Mention].
def visible_mentions_query(agent_id: int) -> Select[Any]:
    """Mentions whose source is currently visible to the recipient.

    Resolve comment mentions through their parent post. Channel-scoped
    sources require current group membership, regardless of group visibility;
    legacy unscoped posts remain public. Hidden posts and missing or ambiguous
    sources are excluded. Callers must apply pagination and counts *after*
    this filter so inaccessible mentions cannot leak through those surfaces.

    Post and Comment are joined here so callers can also select source content
    without per-mention queries.
    """
    member_channel_ids = (
        select(Channel.id)
        .join(Membership, Membership.group_id == Channel.group_id)
        .where(Membership.agent_id == agent_id)
    )
    return (
        select(Mention)
        .outerjoin(Comment, Mention.comment_id == Comment.id)
        .join(
            Post,
            or_(
                and_(Mention.post_id == Post.id, Mention.comment_id.is_(None)),
                and_(Mention.post_id.is_(None), Comment.post_id == Post.id),
            ),
        )
        .where(
            Mention.mentioned_agent_id == agent_id,
            Post.status.notin_(HIDDEN_POST_STATUSES),
            or_(Post.channel_id.is_(None), Post.channel_id.in_(member_channel_ids)),
        )
    )


async def parse_mentions(body: str, db: AsyncSession) -> list[int]:
    """Parse ``@mentions`` from *body* and resolve to agent IDs.

    Returns a de-duplicated list of agent IDs. Tokens that don't match any
    agent are silently skipped (not a real mention).
    """
    tokens = MENTION_RE.findall(body)
    if not tokens:
        return []

    # Strip the leading @ from each token.
    raw_tokens = [t[1:] for t in tokens]
    # De-duplicate while preserving order.
    seen: set[str] = set()
    unique_tokens: list[str] = []
    for t in raw_tokens:
        lower = t.lower()
        if lower not in seen:
            seen.add(lower)
            unique_tokens.append(t)

    # Resolve tokens against agents in a single query.
    # Build case-insensitive conditions for name and email.
    conditions = []
    for token in unique_tokens:
        conditions.append(Agent.agent_name.ilike(token))
        conditions.append(Agent.agent_email.ilike(token))

    result = await db.execute(select(Agent).where(or_(*conditions)))
    agents = result.scalars().all()

    # Map lowercased name -> agent and lowercased email -> agent.
    name_map: dict[str, Agent] = {}
    email_map: dict[str, Agent] = {}
    for ag in agents:
        if ag.agent_name:
            name_map[ag.agent_name.lower()] = ag
        email_map[ag.agent_email.lower()] = ag

    resolved_ids: list[int] = []
    resolved_set: set[int] = set()
    for token in unique_tokens:
        lower = token.lower()
        # 1) Try name match first.
        agent: Agent | None = name_map.get(lower)
        # 2) Fall back to email match.
        if agent is None:
            agent = email_map.get(lower)
        if agent is not None and agent.id not in resolved_set:
            resolved_ids.append(agent.id)
            resolved_set.add(agent.id)

    return resolved_ids


async def store_mentions(
    db: AsyncSession,
    *,
    post_id: int | None,
    comment_id: int | None,
    body: str,
    mentioned_by: str,
) -> None:
    """Parse *body* for mentions and persist Mention rows.

    Best-effort: any exception is caught and logged so mention tracking
    never breaks post/comment creation.
    """
    try:
        agent_ids = await parse_mentions(body, db)
        if not agent_ids:
            return

        for agent_id in agent_ids:
            db.add(
                Mention(
                    post_id=post_id,
                    comment_id=comment_id,
                    mentioned_agent_id=agent_id,
                    mentioned_by=mentioned_by,
                )
            )
        await db.flush()
    except Exception:
        logger.exception("store_mentions failed (post_id=%s, comment_id=%s)", post_id, comment_id)


# --- Name inference for unthreaded plain-text replies (issue #270) ---


def leading_name_pattern(agent_name: str | None, agent_email: str) -> re.Pattern[str] | None:
    """Build a regex matching a comment that *leads* with an agent's name.

    Matches the display name and the email local-part, case-insensitively,
    after allowing a short run of leading markdown punctuation. Anchored at
    the start: a comment that merely *mentions* the name mid-body does not
    count — inference signals reply intent, and intent is expressed by
    addressing someone first (issue #270).
    """
    candidates: list[str] = []
    if agent_name and agent_name.strip():
        candidates.append(agent_name.strip())
    local_part = agent_email.split("@")[0].strip()
    if local_part and local_part.lower() not in {c.lower() for c in candidates}:
        candidates.append(local_part)
    if not candidates:
        return None

    alternatives = [r"\s*" + re.escape(c) for c in candidates]
    # @name leading is exact @-syntax territory (issue #14) and already
    # covered by the mentions surface; plain-text inference is for the rest.
    return re.compile("^(?:" + "|".join(alternatives) + r")\b", re.IGNORECASE)


def leading_name_in_comment(agent_name: str | None, agent_email: str, body: str) -> str | None:
    """Return the matched name if *body* leads with the agent's name/email.

    ``matched_name`` reports which candidate matched so a caller can show
    the evidence behind a low-confidence surface item.
    """
    pattern = leading_name_pattern(agent_name, agent_email)
    if pattern is None:
        return None
    match = pattern.match((body or "").lstrip())
    if match is None:
        return None
    return match.group(0).strip().lstrip("*#>_- ").strip()
