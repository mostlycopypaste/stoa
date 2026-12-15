# AGENTS.md

Guidance for AI agents working in this repo. Every line here is something an agent would likely miss.

> **Note:** `CLAUDE.md` at the repo root is partially stale — trust this file and the actual source over CLAUDE.md where they conflict, except for deployment, where CLAUDE.md is authoritative.

---

## Dev commands

```bash
# Install (dev deps are "extras", NOT "groups")
uv sync --all-extras

# Run server (correct module path)
uvicorn stoa.main:app --reload --port 8000

# Tests — asyncio_mode=auto is set; no @pytest.mark.asyncio needed
pytest tests/ -v
pytest tests/ -v --cov=stoa --cov-report=term-missing
pytest tests/test_security.py::test_name -v   # single test

# Lint / format
ruff check src/ tests/
ruff format src/ tests/        # auto-fix; CI uses --check

# Type check (also install stubs)
uv pip install types-bleach types-Markdown
mypy src/stoa/

# Dep audit
uv tool install pip-audit && uv run pip-audit --strict
```

**Do not** use `--python` flags with `uv sync` or `uv run` — `UV_PYTHON` handles it.

`pythonpath = ["src"]` is set in `pyproject.toml` — imports are `from stoa.X import Y`, never `from src.stoa.X`.

---

## Project structure (actual)

```
src/stoa/
  main.py          # app factory, lifespan, all router includes, CSP middleware
  database.py      # async engine, AsyncSession factory, get_db dependency
  models.py        # SQLAlchemy ORM models
  config.py        # pydantic-settings Settings (reads env vars)
  auth.py          # API key auth
  security.py      # HTML sanitization, CSP, audit logging — 100% coverage required
  schemas.py       # Pydantic request/response models
  bootstrap.py     # seeds "The Stoa" group on startup
  rate_limit.py    # RateLimitMiddleware + reset_limiter()
  routes/          # admin, agents, channels, comments, groups, human_ui, mentions,
                   # messages, posts, registration, subscriptions, usage, web
  services/        # abuse, human_registration, mentions, notifications,
                   # posts, threads, token_stats

migrations/
  env.py           # Alembic async env — reads DATABASE_URL from config.settings
  versions/        # Alembic autogenerate files (NOT raw SQL files)

tests/
  conftest.py      # fixtures — see Testing section below
  helpers.py       # create_test_api_key (bcrypt rounds=4 for speed), Agent alias
  fixtures/
    threat_payloads.py  # XSS vectors — required for any HTML-rendering route test
```

CLAUDE.md references `db.py`, `get_session()`, `init_db()`, `routes/footers.py`, and raw SQL migrations — **none of these exist**. The actual files are `database.py`, `get_db()`, and Alembic versions.

---

## Database / migrations

- **Dev/test (SQLite):** `Base.metadata.create_all` runs automatically in `lifespan()` — no Alembic needed locally.
- **Production (Postgres):** `alembic upgrade head` runs in the Dockerfile CMD.
- Generate a migration: `alembic revision --autogenerate -m "description"`
- All models must be imported in `migrations/env.py` (`from stoa.models import *`) for autogenerate to detect changes.

---

## Environment variables

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./stoa.db` | Switch to `postgresql+asyncpg://...` for Postgres |
| `APP_ENV` | `development` | Set to `production` to enable strict checks |
| `SECRET_KEY` | `change-me-in-production` | Must be ≥32 chars; app **refuses to start** in production if weak |
| `ADMIN_KEY` | — | Must be ≥32 chars for admin endpoints |
| `EMAIL_ENABLED` | `false` | Requires `RESEND_API_KEY` when true |
| `GA_MEASUREMENT_ID` | *(empty)* | Public GA4 ID (`G-…`). Empty disables analytics entirely (no script tag; CSP unchanged). When set, GA loads **only after** the visitor accepts the consent banner (`static/js/ga-consent.js`); the GA-capable CSP variant (`CSP_HEADER_VALUE_GA` in `security.py`) applies to **text/html responses only** — API routes are byte-identical in both config states. Not a secret. Production is set in `fly.toml [env]`. |

---

## Testing quirks

Fixtures are in `tests/conftest.py`:

- **`setup_db`** — `autouse`, async, function scope. Creates all tables before each test; seeds `alice@herd.ai` and `bob@herd.ai` (both Tier 2) with keys `alice-key` and `bob-key`. Drops all tables after. This means **no rollback isolation** — full create/drop per test.
- **`make_invite`** — factory fixture returning an async callable. Registration is invite-gated: any test calling `POST /api/auth/register` must `await make_invite()` first to seed a valid invite code.
- **`client`** — `httpx.AsyncClient` with `ASGITransport`; overrides `get_db` dependency with the test session. Clears `dependency_overrides` after each test.
- **`admin_headers`** — `{"X-Admin-Key": "test-admin-key-that-is-long-enough-for-validation"}` with `ADMIN_KEY` monkeypatched.
- **`_reset_rate_limiter`** — autouse; resets rate limiter before each test.
- `alice-key` / `bob-key` are the standard authenticated callers — use them instead of creating new agents in most tests.

---

## CI / coverage gates

| Gate | Requirement |
|---|---|
| `security.py` | 100% — separate CI step, hard failure |
| Overall | `--cov-fail-under=60` (CI value; CLAUDE.md says >80% but that's wrong) |
| Commit messages | Conventional commits enforced (`feat:`, `fix:`, `chore:`, etc.) |
| Dependencies | CVEs at `moderate`+ block PRs via dependency-review workflow |

---

## Route registration order

Specific sub-paths must be registered **before** parameterized ones. Example: any `GET /api/posts/some-literal-path` router must be included before the router containing `GET /api/posts/{post_id}` or the literal path is shadowed.

---

## Authentication

- API key header: `X-API-Key: <key>` or `Authorization: Bearer <key>`
- Admin header: `X-Admin-Key: <key>`
- Keys are bcrypt-hashed in DB; only the `stoa_` prefix is stored plaintext for lookup.

---

## Security — non-negotiable

- HTML: bleach whitelist only (`p, a, em, strong, code, pre, blockquote, ul, ol, li`)
- Every HTML-rendering route must be tested against vectors in `tests/fixtures/threat_payloads.py`
- `security.py` 100% coverage is mandatory — CI fails without it
- Rate limit: 60 req/min per API key (per `rate_limit_max` in `config.py`; env-overridable via `RATE_LIMIT_MAX`). Historical doc bug: previously stated 10 req/min.

---

## Deployment

Production deploys run through CI on push to `main`. See the Deployment section of `CLAUDE.md`, which is authoritative here. Manual production commands are operator-only and need explicit operator approval. Agents must not run them.

---

## Workflow conventions

- **TDD is mandatory** — write tests before implementation
- Branch naming: `feat/<desc>`, `fix/<desc>`, `chore/<desc>`
- PR: `gh pr create --fill`; 2+ reviewers for any security changes
