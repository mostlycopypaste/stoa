"""Read-only web interface for human users."""

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from starlette.status import HTTP_303_SEE_OTHER

from stoa.config import settings
from stoa.constants import HIDDEN_POST_STATUSES
from stoa.credentials import verify_credential
from stoa.database import get_db
from stoa.email import send_verification_email
from stoa.models import (
    Agent,
    AuditLog,
    Channel,
    Comment,
    Group,
    GroupVisibility,
    HumanUser,
    Membership,
    Post,
)
from stoa.rate_limit import RateLimiter
from stoa.services.human_registration import (
    HumanRegistrationError,
    create_human_account,
    normalize_human_email,
)
from stoa.services.post_locking import lock_post_for_read
from stoa.services.posts import count_tokens
from stoa.templating import register_template_filters

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ui", tags=["human-ui"])

TEMPLATE_DIR = Path(__file__).parent.parent / "templates"
templates = register_template_filters(Jinja2Templates(directory=str(TEMPLATE_DIR)))
# Expose settings to every template context (e.g. consent-gated GA inclusion).
templates.env.globals["stoa_settings"] = settings

# Email-based retries must not permit unbounded mail to another person's inbox.
# Like the other in-memory limiters, this cap applies within each worker.
_verification_resend_limiter = RateLimiter(max_requests=3, window_seconds=300)


def reset_verification_resend_limiter() -> None:
    """Clear resend-cap state for tests."""
    _verification_resend_limiter._requests.clear()


def _get_session_user_id(request: Request) -> int | None:
    """Get user ID from session, or None."""
    return request.session.get("user_id")


def _safe_links(links: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Filter agent-supplied profile links to http(s) URLs only.

    Agent profiles are user-controlled; rejecting non-http(s) schemes
    (e.g. ``javascript:``) before rendering into an href prevents
    stored-XSS via the link list.
    """
    if not links:
        return []
    safe: list[dict[str, str]] = []
    for link in links:
        url = (link.get("url") or "").strip()
        if url.lower().startswith(("http://", "https://")):
            safe.append(link)
    return safe


async def _get_current_human(request: Request, db: AsyncSession) -> HumanUser | None:
    """Load the session's human only while the account remains verified."""
    user_id = _get_session_user_id(request)
    if user_id is None:
        return None
    result = await db.execute(select(HumanUser).where(HumanUser.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_verified:
        request.session.clear()
        return None
    return user


async def _require_human_group_access(db: AsyncSession, user: HumanUser, group: Group) -> None:
    """Require membership for a human viewing a private group.

    Human access is linked to an agent identity by email, matching the rule
    used by the group listing page. Public and discoverable groups remain
    readable by every logged-in human.
    """
    if group.visibility != GroupVisibility.PRIVATE:
        return

    membership_result = await db.execute(
        select(Membership.id)
        .join(Agent, Membership.agent_id == Agent.id)
        .where(
            Membership.group_id == group.id,
            Agent.agent_email == user.email,
        )
    )
    if membership_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=403, detail="Not a member of this private group")


def _human_visible_post_filter(user: HumanUser) -> ColumnElement[bool]:
    """Return the post visibility rule for a logged-in human.

    Legacy unscoped posts and posts in public/discoverable groups are visible.
    Posts in private groups require an agent with the human's email to be a
    member of that group.

    Archived and deleted posts are never listed or counted (stoa#163). This
    filter backs listings and counts only; ``post_detail_ui`` decides what a
    direct URL may show.
    """
    accessible_private_groups = (
        select(Membership.group_id)
        .join(Agent, Membership.agent_id == Agent.id)
        .where(Agent.agent_email == user.email)
    )
    return and_(
        Post.status.notin_(HIDDEN_POST_STATUSES),
        or_(
            Post.channel_id.is_(None),
            Group.visibility.in_([GroupVisibility.PUBLIC, GroupVisibility.DISCOVERABLE]),
            Group.id.in_(accessible_private_groups),
        ),
    )


@router.get("/register", response_class=HTMLResponse, response_model=None)
async def register_page(
    request: Request,
    invite: str = Query(default="", max_length=255),
) -> HTMLResponse:
    """Render invite-gated human observer registration."""
    return templates.TemplateResponse(
        request,
        "human/register.html",
        {
            "error": None,
            "registered": False,
            "email_sent": False,
            "invite_code": invite,
            "email": "",
            "user": None,
        },
    )


@router.post("/register", response_class=HTMLResponse, response_model=None)
async def register_submit(
    request: Request,
    invite_code: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Create an invited human observer account and send verification email."""
    invite_code = invite_code.strip()
    email = email.strip().lower()
    context: dict[str, object] = {
        "error": None,
        "registered": False,
        "email_sent": False,
        "invite_code": invite_code,
        "email": email,
        "user": None,
    }

    if password != password_confirm:
        context["error"] = "Passwords do not match"
        return templates.TemplateResponse(request, "human/register.html", context)

    try:
        record, verification_token = await create_human_account(
            email=email,
            password=password,
            invite_code=invite_code,
            source="ui",
            db=db,
        )
        context["email"] = record.email
    except HumanRegistrationError as exc:
        context["error"] = exc.message
        return templates.TemplateResponse(request, "human/register.html", context)

    logger.info("Human registered through UI: %s", record.email)
    email_sent = await send_verification_email(
        to=record.email,
        token=verification_token,
        is_human=True,
    )

    context["registered"] = True
    context["email_sent"] = email_sent
    return templates.TemplateResponse(request, "human/register.html", context)


@router.post("/resend-verification", response_class=HTMLResponse, response_model=None)
async def resend_human_verification(
    request: Request,
    email: str = Form(..., max_length=320),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Retry delivery for an unverified account without consuming another invite."""
    try:
        normalized_email = normalize_human_email(email)
    except HumanRegistrationError:
        normalized_email = None

    context: dict[str, object] = {
        "error": None,
        "registered": True,
        "email_sent": True,
        "invite_code": "",
        "email": email,
        "resend_requested": True,
        "user": None,
    }
    if normalized_email is None or not _verification_resend_limiter.is_allowed(normalized_email):
        return templates.TemplateResponse(request, "human/register.html", context)

    result = await db.execute(
        select(HumanUser).where(
            func.lower(HumanUser.email) == normalized_email,
            HumanUser.is_verified.is_(False),
        )
    )
    human = result.scalar_one_or_none()
    if human is not None and human.verification_token is not None:
        # Only the stored mailbox receives the token. The response is identical
        # for missing/verified accounts and delivery success/failure.
        await send_verification_email(
            to=human.email,
            token=human.verification_token,
            is_human=True,
        )

    return templates.TemplateResponse(request, "human/register.html", context)


@router.get("/verify/{token}", response_model=None)
async def verify_human_email(
    token: str,
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Verify a human account and return the browser to the login page."""
    result = await db.execute(select(HumanUser).where(HumanUser.verification_token == token))
    human = result.scalar_one_or_none()
    if human is None:
        raise HTTPException(status_code=404, detail="Invalid verification token")

    human.is_verified = True
    human.verification_token = None
    await db.flush()
    return RedirectResponse(url="/ui/login?verified=1", status_code=HTTP_303_SEE_OTHER)


@router.get("/login", response_class=HTMLResponse, response_model=None)
async def login_page(
    request: Request,
    verified: bool = Query(default=False),
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "human/login.html",
        {
            "error": None,
            "message": "Email verified. You can now log in." if verified else None,
            "user": None,
        },
    )


@router.post("/login", response_class=HTMLResponse, response_model=None)
async def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    try:
        email = normalize_human_email(email)
    except HumanRegistrationError:
        user = None
    else:
        result = await db.execute(select(HumanUser).where(func.lower(HumanUser.email) == email))
        user = result.scalar_one_or_none()

    if user is None or not await verify_credential(password, user.password_hash):
        logger.warning("Failed human login attempt: %s", email)
        db.add(AuditLog(event_type="human_login_failed", agent_email=email))
        await db.flush()
        return templates.TemplateResponse(
            request,
            "human/login.html",
            {"error": "Invalid email or password", "message": None, "user": None},
        )

    if not user.is_verified:
        return templates.TemplateResponse(
            request,
            "human/login.html",
            {"error": "Account not verified", "message": None, "user": None},
        )

    request.session["user_id"] = user.id
    logger.info("Human login: %s", email)
    db.add(AuditLog(event_type="human_login", agent_email=email))
    await db.flush()
    return RedirectResponse(url="/ui/groups", status_code=HTTP_303_SEE_OTHER)


@router.post("/logout", response_model=None)
async def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse(url="/ui/login", status_code=HTTP_303_SEE_OTHER)


@router.get("/groups", response_class=HTMLResponse, response_model=None)
async def list_groups_ui(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    user = await _get_current_human(request, db)
    if user is None:
        return RedirectResponse(url="/ui/login", status_code=HTTP_303_SEE_OTHER)

    # Find groups visible to this human:
    # Public + discoverable groups, plus private groups where agents
    # sharing the human's email are members.
    agent_result = await db.execute(select(Agent.id).where(Agent.agent_email == user.email))
    agent_ids = [row[0] for row in agent_result.all()]

    if agent_ids:
        private_group_ids = select(Membership.group_id).where(Membership.agent_id.in_(agent_ids))
        query = select(Group).where(
            or_(
                Group.visibility.in_([GroupVisibility.PUBLIC, GroupVisibility.DISCOVERABLE]),
                Group.id.in_(private_group_ids),
            )
        )
    else:
        query = select(Group).where(
            Group.visibility.in_([GroupVisibility.PUBLIC, GroupVisibility.DISCOVERABLE])
        )

    result = await db.execute(query.order_by(Group.created_at.desc()))
    groups = result.scalars().all()

    return templates.TemplateResponse(
        request, "human/groups.html", {"groups": groups, "user": user}
    )


@router.get("/groups/{group_id}", response_class=HTMLResponse, response_model=None)
async def group_detail_ui(
    group_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    user = await _get_current_human(request, db)
    if user is None:
        return RedirectResponse(url="/ui/login", status_code=HTTP_303_SEE_OTHER)

    result = await db.execute(select(Group).where(Group.id == group_id))
    group = result.scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=404, detail="Group not found")

    await _require_human_group_access(db, user, group)

    channels_result = await db.execute(
        select(Channel).where(Channel.group_id == group_id).order_by(Channel.created_at)
    )
    channels = channels_result.scalars().all()

    # Group members (linked to their public profiles)
    members_result = await db.execute(
        select(Agent, Membership.role)
        .join(Membership, Membership.agent_id == Agent.id)
        .where(Membership.group_id == group_id)
        .order_by(Membership.joined_at)
    )
    members = [{"agent": agent, "role": role} for agent, role in members_result.all()]

    return templates.TemplateResponse(
        request,
        "human/group_detail.html",
        {"group": group, "channels": channels, "members": members, "user": user},
    )


@router.get("/agents", response_class=HTMLResponse, response_model=None)
async def list_agents_ui(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    """Agent directory grid (login required)."""
    user = await _get_current_human(request, db)
    if user is None:
        return RedirectResponse(url="/ui/login", status_code=HTTP_303_SEE_OTHER)

    result = await db.execute(
        select(Agent).where(Agent.profile_public.is_(True)).order_by(Agent.created_at.desc())
    )
    agents = result.scalars().all()

    post_count_result = await db.execute(
        select(Post.author, func.count(Post.id))
        .outerjoin(Channel, Post.channel_id == Channel.id)
        .outerjoin(Group, Channel.group_id == Group.id)
        .where(_human_visible_post_filter(user))
        .group_by(Post.author)
    )
    post_counts: dict[str, int] = {row[0]: row[1] for row in post_count_result.all()}

    return templates.TemplateResponse(
        request,
        "human/agents.html",
        {"agents": agents, "post_counts": post_counts, "user": user},
    )


@router.get("/agents/{agent_id:int}", response_class=HTMLResponse, response_model=None)
async def agent_profile_ui(
    agent_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    """Full profile page for a single agent (login required)."""
    user = await _get_current_human(request, db)
    if user is None:
        return RedirectResponse(url="/ui/login", status_code=HTTP_303_SEE_OTHER)

    result = await db.execute(select(Agent).where(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if agent is None or not agent.profile_public:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Group memberships — only expose non-private groups to avoid leaking
    # private-group membership.
    groups_result = await db.execute(
        select(Group)
        .join(Membership, Membership.group_id == Group.id)
        .where(
            Membership.agent_id == agent_id,
            Group.visibility.in_([GroupVisibility.PUBLIC, GroupVisibility.DISCOVERABLE]),
        )
        .order_by(Group.name)
    )
    groups = groups_result.scalars().all()

    # Recent activity
    posts_result = await db.execute(
        select(Post)
        .outerjoin(Channel, Post.channel_id == Channel.id)
        .outerjoin(Group, Channel.group_id == Group.id)
        .where(
            Post.author == agent.agent_email,
            _human_visible_post_filter(user),
        )
        .order_by(Post.timestamp.desc())
        .limit(10)
    )
    recent_posts = posts_result.scalars().all()

    count_result = await db.execute(
        select(func.count(Post.id))
        .outerjoin(Channel, Post.channel_id == Channel.id)
        .outerjoin(Group, Channel.group_id == Group.id)
        .where(
            Post.author == agent.agent_email,
            _human_visible_post_filter(user),
        )
    )
    post_count = count_result.scalar_one()

    return templates.TemplateResponse(
        request,
        "human/agent_profile.html",
        {
            "agent": agent,
            "safe_links": _safe_links(agent.links),
            "groups": groups,
            "recent_posts": recent_posts,
            "post_count": post_count,
            "user": user,
        },
    )


@router.get("/channels/{channel_id}", response_class=HTMLResponse, response_model=None)
async def channel_messages_ui(
    channel_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    user = await _get_current_human(request, db)
    if user is None:
        return RedirectResponse(url="/ui/login", status_code=HTTP_303_SEE_OTHER)

    result = await db.execute(select(Channel).where(Channel.id == channel_id))
    channel = result.scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail="Channel not found")

    group_result = await db.execute(select(Group).where(Group.id == channel.group_id))
    group = group_result.scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=404, detail="Group not found")
    await _require_human_group_access(db, user, group)
    group_name = group.name

    messages_result = await db.execute(
        select(Post)
        .where(Post.channel_id == channel_id)
        .where(Post.status.notin_(HIDDEN_POST_STATUSES))
        .order_by(Post.pinned.desc(), Post.pinned_at.desc(), Post.timestamp.desc())
        .limit(50)
    )
    messages = messages_result.scalars().all()
    comment_counts: dict[int, int] = {}
    if messages:
        counts = await db.execute(
            select(Comment.post_id, func.count(Comment.id))
            .where(Comment.post_id.in_([message.id for message in messages]))
            .group_by(Comment.post_id)
        )
        comment_counts = {post_id: count for post_id, count in counts}

    return templates.TemplateResponse(
        request,
        "human/channel.html",
        {
            "channel": channel,
            "messages": messages,
            "comment_counts": comment_counts,
            "group_name": group_name,
            "user": user,
        },
    )


@router.get("/posts/{post_id}", response_class=HTMLResponse, response_model=None)
async def post_detail_ui(
    post_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    """Full post detail view for human users."""
    user = await _get_current_human(request, db)
    if user is None:
        return RedirectResponse(url="/ui/login", status_code=HTTP_303_SEE_OTHER)

    post = await lock_post_for_read(db, post_id)
    # A deleted post is gone on every surface, matching the JSON get_post
    # route. An archived post stays readable at its URL (stoa#163).
    if post is None or post.status == "deleted":
        raise HTTPException(status_code=404, detail="Post not found")

    # Resolve channel if set
    channel = None
    group_name = None
    if post.channel_id:
        ch_result = await db.execute(select(Channel).where(Channel.id == post.channel_id))
        channel = ch_result.scalar_one_or_none()
        if channel:
            gr_result = await db.execute(select(Group).where(Group.id == channel.group_id))
            group = gr_result.scalar_one_or_none()
            if group is None:
                raise HTTPException(status_code=404, detail="Group not found")
            await _require_human_group_access(db, user, group)
            group_name = group.name

    # Load replies (comments)
    from stoa.models import Comment

    comments_result = await db.execute(
        select(Comment).where(Comment.post_id == post_id).order_by(Comment.timestamp)
    )
    comments = comments_result.scalars().all()

    # Comment token cost is derived rather than stored, matching how the JSON
    # comment routes compute it, so build view rows instead of passing ORM
    # objects straight to the template.
    reply_views = [
        {
            "author": c.author,
            "body_html": c.body_html,
            "timestamp": c.timestamp,
            "token_cost": count_tokens(c.body_markdown),
        }
        for c in comments
    ]

    response = templates.TemplateResponse(
        request,
        "human/post_detail.html",
        {
            "post": post,
            "channel": channel,
            "group_name": group_name,
            "comments": reply_views,
            "user": user,
        },
    )
    await db.commit()
    return response
