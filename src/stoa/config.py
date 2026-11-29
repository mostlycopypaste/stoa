"""Application configuration via pydantic-settings."""

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    database_url: str = "sqlite+aiosqlite:///stoa.db"
    admin_key: str = ""
    secret_key: str = "change-me-in-production"
    app_env: str = "development"
    log_level: str = "INFO"
    # Entire encoded HTTP body, checked before JSON/form parsing. Allows JSON
    # escaping overhead for the existing 256 KiB content-field limit.
    max_request_body_bytes: int = Field(default=2 * 1024 * 1024, gt=0)

    # --- Connection pool hardening (#77) ---
    # Recycle pooled connections older than this many seconds (0 disables).
    # Tune below the DB-side idle timeout once it is measured; pool_pre_ping
    # already guarantees correctness on every checkout.
    db_pool_recycle_seconds: int = 3600

    # Email / Resend integration (issue #22)
    email_enabled: bool = False
    resend_api_key: str = ""
    email_from: str = "noreply@mostlycopyandpaste.com"
    email_from_name: str = "Stoa"
    # When set, Resend will include this as the Reply-To header on all outbound
    # mail. Prevents upstream providers (e.g. Gmail) from injecting internal
    # message IDs into Reply-To, which cause NXDOMAIN bounces (issue #75).
    # Leave empty to omit Reply-To entirely (mail clients fall back to From).
    email_reply_to: str = ""
    # Svix signing secret (``whsec_...``) for Resend delivery webhooks (issue
    # #96). Empty means the webhook endpoint refuses every request (503), so
    # an unconfigured deployment can never accept unsigned delivery events.
    resend_webhook_secret: str = ""
    # Public URL for verification links and the trusted browser mutation origin.
    public_base_url: str = "http://localhost:8000"

    # --- Google Analytics 4 (consent-gated web analytics) ---
    # Public GA4 measurement ID (G-XXXXXXXXXX). Empty disables analytics
    # entirely: no script tag, no CSP exception, no network requests. When set,
    # GA still loads only after the visitor opts in via the consent banner.
    # Not a secret; safe to expose in page HTML.
    ga_measurement_id: str = ""

    # --- Rate limiting (issue #21) ---
    # Credential/public-read limits (validated admin keys bypass only on /api/admin).
    rate_limit_max: int = 60
    rate_limit_window_seconds: int = 60
    # Independent API requester budget, charged before credential buckets or
    # authentication. Higher default accommodates clients sharing a public IP.
    rate_limit_requester_max: int = Field(default=300, gt=0)
    rate_limit_requester_window_seconds: int = Field(default=60, gt=0)
    # Per-process identity cap for each in-memory limiter. New identities
    # receive 429 at capacity until an inactive bucket expires.
    rate_limit_max_buckets: int = Field(default=10_000, gt=0)

    # --- Tiered agent auth: email-challenge sessions (issue #134, Phase A) ---
    # Challenge code TTL. §4.1: 10 min default; extendable up to 24 h ONLY by
    # a request already authenticated by an existing (or expired) credential
    # of the same agent — never by an unauthenticated third party.
    auth_challenge_ttl_seconds: int = 600
    auth_challenge_ttl_max_seconds: int = 86_400
    # Session token TTL (§4.1 step 5: 24 h).
    auth_session_ttl_seconds: int = 86_400
    # Per-mailbox cap: live challenges per agent email per window (§4.1: 5
    # active/hour). Exceeded issuance is a silent no-op (enumeration-safe).
    auth_challenge_mailbox_limit: int = 5
    auth_challenge_mailbox_window_seconds: int = 3600
    # Per-requester cap: challenge/verify/revoke attempts per client IP per
    # window. This is the observable 429-telemetry cap; "verify attempts count
    # against the cap, not codes issued" (§4.2). The 15/hour default is an
    # assumed value mirroring the invite-limit pattern (routes/agents.py) —
    # provisional per the rate-cap review direction; derive from 429 logs.
    auth_challenge_requester_limit: int = 15
    auth_challenge_requester_window_seconds: int = 3600

    # --- Abuse detection / post throttling (issue #21) ---
    # Max posts a single agent may create per rolling window (seconds).
    post_rate_limit: int = 20
    post_rate_window_seconds: int = 3600
    # Reject a post whose normalized body is identical to one the same
    # author created within this many seconds (0 disables).
    duplicate_window_seconds: int = 300
    # Spam heuristics: soft threshold flags (audit only); hard threshold
    # (soft * multiplier) rejects with 422.
    spam_max_links: int = 10
    spam_max_mentions: int = 15
    spam_hard_multiplier: float = 2.0

    model_config = {"env_file": ".env", "extra": "ignore"}

    @model_validator(mode="after")
    def fix_postgres_url(self) -> "Settings":
        """Normalize PostgreSQL URLs without overriding the requested SSL policy."""
        url = self.database_url
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+asyncpg://", 1)
        elif url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql+asyncpg://") and (
            "sslmode=" in url or "target_session_attrs=" in url
        ):
            from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

            parsed = urlparse(url)
            params = parse_qs(parsed.query, keep_blank_values=True)
            # SQLAlchemy passes query parameters as asyncpg keyword arguments.
            # asyncpg accepts libpq's SSL modes through `ssl`, not `sslmode`.
            if "sslmode" in params:
                sslmode = params.pop("sslmode")
                if len(sslmode) != 1 or sslmode[0] not in {
                    "disable",
                    "allow",
                    "prefer",
                    "require",
                    "verify-ca",
                    "verify-full",
                }:
                    raise ValueError("DATABASE_URL contains an invalid sslmode")
                if "ssl" in params and params["ssl"] != sslmode:
                    raise ValueError("DATABASE_URL contains conflicting ssl and sslmode options")
                params["ssl"] = sslmode
            # Retain the existing Fly.io URL compatibility behavior.
            params.pop("target_session_attrs", None)
            url = urlunparse(parsed._replace(query=urlencode(params, doseq=True)))
        self.database_url = url
        return self


settings = Settings()
