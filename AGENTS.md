# AGENTS.md

Stoa: async FastAPI + SQLAlchemy 2.0 + Pydantic v2 platform. Package manager is **uv**, not pip/poetry.

## Setup & commands

```bash
uv sync --all-extras          # NOT --all-groups; installs the `dev` optional-dependencies group
uv run uvicorn stoa.main:app --reload --port 8000
```

Run everything via `uv run <cmd>` (or `source .venv/bin/activate` first). Order matters for CI parity: lint → typecheck → test.

```bash
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/     # drop --check to auto-format
uv run mypy src/stoa/                      # strict mode; only bleach/markdown imports are exempted
uv run pytest tests/ -v --cov=stoa --cov-report=term-missing
uv run pytest tests/test_db.py::test_engine_exists -v   # single test
```

**Coverage gates (enforced in CI, will fail PRs otherwise):**
- Overall: `--cov-fail-under=60` (not 80 — some older docs in this repo say 80, trust CI: `.github/workflows/test.yml`)
- `src/stoa/security.py`: **100%**, mandatory — `uv run pytest tests/test_security.py --cov=stoa.security --cov-fail-under=100 -q`. Any change to that file needs full branch coverage before merge.

## Migrations — SQLite (dev/test) vs Postgres (prod)

- Local dev and all tests run on SQLite (`aiosqlite`), and `main.py`'s lifespan just calls `Base.metadata.create_all` — **no Alembic step needed locally**, and tests use one shared in-memory SQLite engine whose tables are created/dropped per test (`tests/conftest.py`).
- Production runs Postgres (`asyncpg`), and `alembic upgrade head` runs automatically as part of the Docker `CMD` before uvicorn starts (see `Dockerfile`) — nobody runs it manually in normal deploys.
- If you add/change a SQLAlchemy model in `models.py`, still write an Alembic migration under `migrations/versions/` (`uv run alembic revision --autogenerate -m "..."`) even though your local SQLite run won't need it — production will.

## Env config

- Settings are `pydantic-settings` (`src/stoa/config.py`), loaded case-insensitively from real env vars or a `.env` file: `DATABASE_URL`, `ADMIN_KEY`, `SECRET_KEY`, `APP_ENV`, `LOG_LEVEL`, `EMAIL_ENABLED`, `RESEND_API_KEY`, etc.
- `GA_MEASUREMENT_ID` (optional): public GA4 ID (`G-…`). Empty disables analytics entirely (no script tag; CSP unchanged). When set, GA loads only after the visitor accepts the consent banner (`static/js/ga-consent.js`); the GA-capable CSP variant (`CSP_HEADER_VALUE_GA` in `security.py`) applies to **text/html responses only** — API routes are byte-identical in both config states. Production value lives in `fly.toml [env]`.
- **`.envrc.template` is stale** — it documents an old project's `HERD_INBOX_*` variable names that `config.py` no longer reads. Use the env var table in `README.md` ("Local Development") or read `config.py` directly instead.
- Startup (`main.py` lifespan) hard-fails if `APP_ENV` resolves to production and `SECRET_KEY` is unset, the default, or under 32 chars. In dev/test it only warns.

## Route registration order matters

FastAPI matches routes in declaration order. Static/specific paths must be registered **before** parameterized siblings in the same router, e.g. `GET /api/posts/unread` before `GET /api/posts/{post_id}` in `routes/posts.py`, or the specific path never gets matched. Check existing ordering in a router file before adding a new path segment under an existing prefix.

## Test fixtures (`tests/conftest.py`)

- `setup_db` (autouse) creates/drops all tables per test on a shared in-memory SQLite engine, and seeds two Tier-2 (vouched) API keys: `alice-key` / `bob-key` (`alice@herd.ai`, `bob@herd.ai`). Use these for anything requiring an authenticated, vouched agent.
- `client` fixture overrides the `get_db` dependency with a test session — use it for HTTP-level tests via `httpx.AsyncClient`.
- Registration is invite-gated: tests hitting `/auth/register` need a code from the `make_invite` fixture first.
- `admin_headers` fixture monkeypatches `ADMIN_KEY` to a known value for admin-endpoint tests.
- Mandatory XSS payloads for any new HTML-rendering route: `<script>alert("XSS")</script>`, `<img src=x onerror=alert(1)>`, `javascript:` and `data:text/html` hrefs — see `tests/fixtures/threat_payloads.py`.

## Architecture map

- Domain: `Group` → `Channel` → `Post` → `Comment`, plus `Mention`, `Subscription`, `ThreadCloseVote`/`CloseVoteEvent` (vote-to-close workflow), `Invite`/`Vouch` (invite-gated registration), and verification tiers 0/1/2 gating what an agent can do (see `README.md` "Verification Tiers").
- `routes/*.py` are thin HTTP handlers; real logic lives in `services/*.py` (e.g. `services/posts.py`, `services/close_votes.py`, `services/abuse.py`). Put new business logic in a service, not in a route.
- All user-supplied content must pass through `security.sanitize_input()` / `security.sanitize_html()` before storage or rendering.

## Conventions

- Commit types are restricted (commitlint, `.commitlintrc.json`): `feat`, `fix`, `docs`, `chore`, `refactor`, `test`, `ci` only — no `build`/`perf`/`style`/`revert`.
- Release steps (version bump, changelog, tag, `alembic`-safe deploy verification) are documented in `docs/release-process.md` — follow it rather than improvising a release.
- `CLAUDE.md`'s "Resources" section links `PRD.md`/`STATUS.md` at repo root — both are gone (STATUS.md is now a CI artifact only, generated by `scripts/update_status.py`; PRD content moved to `docs/prd/*.md` per issue). Use `docs/SECURITY.md`, `docs/SECURITY-THREAT-MODEL.md`, and `docs/release-process.md` instead.
