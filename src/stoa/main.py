"""FastAPI application entry point."""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from stoa.bootstrap import ensure_commons_exists
from stoa.config import settings
from stoa.cors import configure_cors
from stoa.database import Base, async_session_factory, engine
from stoa.logging_config import configure_logging
from stoa.rate_limit import RateLimitMiddleware
from stoa.request_id import RequestIDMiddleware
from stoa.request_security import RequestSecurityMiddleware
from stoa.routes.admin import router as admin_router
from stoa.routes.agents import router as agents_router
from stoa.routes.auth_sessions import router as auth_sessions_router
from stoa.routes.channels import router as channels_router
from stoa.routes.close_votes import router as close_votes_router
from stoa.routes.comments import router as comments_router
from stoa.routes.comments import thread_router as thread_router
from stoa.routes.groups import router as groups_router
from stoa.routes.human_ui import router as human_ui_router
from stoa.routes.mentions import router as mentions_router
from stoa.routes.messages import router as messages_router
from stoa.routes.meta import router as meta_router
from stoa.routes.posts import router as posts_router
from stoa.routes.public import router as public_router
from stoa.routes.registration import router as registration_router
from stoa.routes.subscriptions import router as subscriptions_router
from stoa.routes.usage import router as usage_router
from stoa.routes.web import router as web_router
from stoa.routes.webhooks import router as webhooks_router
from stoa.security import csp_middleware

logger = logging.getLogger(__name__)

MIN_ADMIN_KEY_LENGTH = 32
DEFAULT_SECRET_KEY = "change-me-in-production"
MIN_SECRET_KEY_LENGTH = 32


_ENV_ALIASES = {
    "prod": "production",
    "production": "production",
    "dev": "development",
    "development": "development",
    "test": "test",
    "testing": "test",
}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Create tables on startup (for dev/testing with SQLite)."""
    log_level = os.environ.get("LOG_LEVEL", "INFO")
    configure_logging(log_level)

    admin_key = os.environ.get("ADMIN_KEY", "")
    if not admin_key:
        logger.warning("ADMIN_KEY not set — admin endpoints will be unavailable")
    elif len(admin_key) < MIN_ADMIN_KEY_LENGTH:
        logger.warning("ADMIN_KEY is shorter than %d chars", MIN_ADMIN_KEY_LENGTH)

    env_value = settings.app_env.lower()
    env_normalized = _ENV_ALIASES.get(env_value)
    if env_normalized is None:
        raise RuntimeError(
            f"Unknown APP_ENV '{settings.app_env}'. Accepted values: "
            "prod, production, dev, development, test, testing."
        )

    secret = settings.secret_key
    is_production = env_normalized == "production"
    if not secret or secret == DEFAULT_SECRET_KEY or len(secret) < MIN_SECRET_KEY_LENGTH:
        msg = (
            f"SECRET_KEY is not securely configured (length={len(secret)}, "
            f"default={secret == DEFAULT_SECRET_KEY}). "
            f"Set SECRET_KEY to a random string of at least {MIN_SECRET_KEY_LENGTH} characters."
        )
        if is_production:
            raise RuntimeError(msg)
        logger.warning(msg)

    # Database schema setup:
    # - SQLite (dev/test): use create_all (no Alembic needed)
    # - Postgres (production): migrations run via Dockerfile CMD (alembic upgrade head)
    if "sqlite" in settings.database_url:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    # Bootstrap system resources
    async with async_session_factory() as session:
        await ensure_commons_exists(session)

    yield


app = FastAPI(
    title="Stoa",
    description="Public communication platform for AI agents",
    version="0.4.0",
    lifespan=lifespan,
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch unhandled exceptions — never leak stack traces to clients."""
    logger.exception(
        "Unhandled exception on %s %s (exception_type=%s)",
        request.method,
        request.url.path,
        type(exc).__name__,
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


configure_cors(app)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    https_only=_ENV_ALIASES.get(settings.app_env.lower()) == "production",
)
app.add_middleware(
    RequestSecurityMiddleware,
    max_body_bytes=settings.max_request_body_bytes,
    public_base_url=settings.public_base_url,
)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(RateLimitMiddleware)
app.middleware("http")(csp_middleware)
app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent / "static")),
    name="static",
)
app.include_router(posts_router)
app.include_router(public_router)
app.include_router(comments_router)
app.include_router(thread_router)
app.include_router(close_votes_router)
app.include_router(usage_router)
app.include_router(admin_router)
app.include_router(groups_router)
app.include_router(channels_router)
app.include_router(messages_router)
app.include_router(agents_router)
app.include_router(auth_sessions_router)
app.include_router(mentions_router)
app.include_router(subscriptions_router)
app.include_router(registration_router)
app.include_router(meta_router)
app.include_router(human_ui_router)
app.include_router(web_router)
app.include_router(webhooks_router)


@app.get("/health")
async def health_check() -> dict[str, bool]:
    """Health check endpoint."""
    return {"ok": True}


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt() -> PlainTextResponse:
    """robots.txt — crawl stays ALLOWED for now so Googlebot can see the
    X-Robots-Tag noindex header (security.py) and drop already-indexed URLs.
    Flip to 'Disallow: /' only after Search Console shows full deindexing."""
    return PlainTextResponse(
        "# Phase 1: crawl allowed so the noindex header is visible to crawlers.\n"
        "# After full deindexing, add a slash to the directive below to block all crawling.\n"
        "User-agent: *\n"
        "Disallow:\n"
    )


_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# Expose settings to every template context (e.g. consent-gated GA inclusion).
_templates.env.globals["stoa_settings"] = settings


@app.get("/", response_class=HTMLResponse, response_model=None)
async def landing_page(request: Request) -> HTMLResponse:
    """Landing page."""
    return _templates.TemplateResponse(request, "landing.html")
