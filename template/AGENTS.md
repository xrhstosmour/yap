# FastAPI Backend

Production-ready FastAPI backend with authentication, multi-tenancy,
background tasks, and comprehensive security features.

## What's provided

### Authentication and authorization
- JWT access + refresh tokens with `jti` blacklisting via Redis.
- TOTP 2FA with encrypted secrets, recovery codes, replay prevention.
- WebAuthn passkeys.
- Magic link (passwordless) login via email.
- Google OAuth 2.0, and Sign in with Apple, native (`POST /auth/apple/native`,
  identity token and nonce from the app) and web (`GET /auth/apple`). Extensible
  to Microsoft via the `OAuthProvider` enum.
- Account deletion unlinks every provider and revokes the Apple refresh token,
  which the app gets by also sending its `authorization_code` to the native
  endpoint. Without it there is nothing to revoke.
- API key authentication (SHA-256-hashed, prefix-based scoping).
- `token_version` column invalidates all JWTs on password change or admin revoke.
- Step-up proof for actions that give a stolen session a lasting hold:
  `POST /auth/2fa/enroll`, `POST /auth/2fa/confirm`, `POST /auth/webauthn/register/begin`
  and `DELETE /users/me`. The authenticator code when 2FA is on, else the password,
  else, for an account with no password, a sign in under ten minutes old, read from
  the `auth_time` claim a refresh keeps as it was. Failure is 401 with code
  `REAUTH_REQUIRED` and `reason` naming the proof that failed, `password`, `code` or
  `sign_in`. Wrong passwords count against an attempt limit of their own,
  apart from the one for authenticator codes. Accounts made by a social sign in carry
  an unusable password hash (`!` prefix). An email or password change by
  `PATCH /users/me`, and a password change by `POST /auth/change-password`, take the
  same check, reading the code from `totp_code`, and ask for `current_password` as
  well whenever the account has one, checked before the code so a wrong password
  never spends it.
  `POST /auth/2fa/recovery-codes/renew` asks for the password and no code, so a lost
  phone can still renew, and an account with no password proves itself with a sign in
  under ten minutes old instead.
  A password reset also removes the account's passkeys and API keys, and keeps its 2FA,
  so the mailbox alone does not get past it.
- A provider identity (Google, Apple) that links to an email-matched account which
  is not verified first takes the account over: unusable password, `token_version`
  bumped, mailed links revoked, passkeys, 2FA and API keys removed, email marked
  verified. An email change waits in `pending_email`, so the account keeps its address
  until the link mailed to the new one is opened, and a password change or reset drops
  it. Each change request also mails the current address a notice, with the new address
  masked, whether the owner or an administrator asked. A verification link is bound to
  the address it was mailed to. One live reset, magic link and verification token per
  user, all revoked on a password change or once an email change completes.

### Multi-tenancy
- `tenant_id` on all models via `BaseModel`.
- Automatic tenant scoping in `BaseRepository._apply_tenant_filter()`.
- Tenant context propagated via `contextvars` from JWT claims or API keys.
- System tenant fallback for unscoped operations.

### Data and storage
- PostgreSQL with `pg_trgm` and `unaccent` extensions.
- Full-text search (`to_tsvector`/`plainto_tsquery`) + trigram similarity.
- Greeklish transliteration and Greek language support.
- `SearchMixin` for reusable multi-field search on any model.
- S3-compatible object storage, `SeaweedFS` locally, with SHA-256 dedup,
  thumbnails, presigned URLs.
- PII fields (`email`, `phone` on `User`) encrypted at rest via `EncryptedString`
  (Fernet); deterministic HMAC search hashes (`email_hash`, `phone_hash`) support
  exact-match lookups without exposing ciphertext to search or indexes.
- Soft deletes with `graveyard` tombstone table for recovery.
- Alembic migrations in `migrations/`.
- Multi-database engine with header-based routing for preview/demo/staging isolation.

### Background processing
- Celery workers with RabbitMQ broker (AMQPS/TLS).
- RedBeat or Celery beat for periodic tasks.
- Email sending, cache warming, outbox event dispatch, data cleanup.

### Reliability
- Idempotency via `X-Idempotency-Key` header on mutating endpoints.
- `CacheService.get_or_set()` prevents cache stampedes: callers race for a
  short-lived per-key lock on a miss, losers poll for the winner's result
  instead of recomputing in parallel.
- Rate limiting per user and per API key (Redis sliding window).
- A global limit in front of every route (`GlobalRateLimitMiddleware`): 600 requests a
  minute for a valid, not revoked access token, keyed by user, 300 for anyone else, keyed
  by client IP (IPv6 by its /64). An `X-API-Key` is not verified there, so it is counted
  under a hash of the whole value (300) as well as under the IP, never instead of it, and
  a made-up key per request gains nothing. A caller collecting 30 answers of 404, 405 or
  422 in a minute is refused for five minutes under those same keys, counted after the
  response is sent. Because a key is also counted by IP, from one IP its cap is the
  smaller of the key and IP allowances, and a key holder sharing an IP (or IPv6 /64) with
  a prober is blocked with it. That is kept on purpose, it is what closes the bypass.
  Probes (`/api/v1/live`, `/ready`, `/health`), OPTIONS, WebSockets and `/admin`
  are exempt. Counters live under their own hash tagged Redis keys, so Redis Cluster
  works, and fail open, every Redis step is cut off after one second. With Traefik, the
  router also has an edge limit per client (IPv6 by its /64), above the application's own
  tiers, 30 requests a second with a burst of 200, probes excluded. Tune the application
  limits through `RATE_LIMIT_GLOBAL_*` and `ABUSE_*`, the edge one through
  `TRAEFIK_RATE_LIMIT_AVERAGE` and `TRAEFIK_RATE_LIMIT_BURST` in `.env`. Behind a CDN or
  load balancer set `TRAEFIK_RATE_LIMIT_IP_DEPTH` to the number of proxies in front of
  Traefik (default 0, the connecting address), or every client is counted as the proxy.
- Resilient container startup with retries.

### Compliance
- GDPR account deletion (Article 17): anonymizes PII, revokes keys, invalidates JWTs.
- GDPR data export (Article 20): JSON with profile, API keys, audit activity, and
  every row of every table pointing at the account, as classified in
  `app/core/personal_data.py` and `personal_data_project.py`. A test fails
  until a new column pointing at the account is exported or withheld.
- Audit logging on all significant actions.

### Observability
- Structured JSON logging via `structlog` with correlation IDs.
- OpenTelemetry distributed tracing.
- Sentry/GlitchTip error tracking.
- Health endpoints: REST liveness/readiness probes, plus authenticated WebSocket
  streams for live health (`/ws/health`, any user) and metrics (`/ws/metrics`,
  superuser-only, pool/cache stats). Sockets look the user up on a short session
  of their own, so none holds a pool connection while open. Per worker process:
  `WS_MAX_CONNECTIONS_PER_USER` (3) and `WS_MAX_CONNECTIONS_TOTAL` (200), accepted
  and closed with code 1013, `WS_MAX_ADMIN_CONNECTIONS` (5) for `/ws/metrics` sockets,
  which do not count against the total, `WS_MAX_LIFETIME_SECONDS` (3600),
  `WS_MAX_MESSAGE_BYTES` (1024, close code 1009). `/ws/metrics` re-checks the
  admin about every 30 seconds. A ticket carries the user's `token_version`, so a
  revoke voids unused tickets and, on `/ws/metrics` only, closes the open socket.
  `/ws/health` checks it at the handshake alone.

## Where things live

```
app/
  api/v1/           Route handlers, thin, delegate to services
  schemas/          Pydantic request/response models
  services/         Business logic, orchestrates repositories
  repositories/     Database queries (BaseRepository generic CRUD)
    mixins/         Reusable query mixins (SearchMixin)
  models/           SQLModel table definitions (BaseModel with tenant_id)
  core/             Settings, security, cache, rate limiting, logging, encryption
  tasks/            Celery background tasks
  dependencies.py   FastAPI dependency injection (CurrentUser, SessionDependency, etc.)
  database.py       Async engine and session factory
  main.py           FastAPI app factory

migrations/         Alembic versions
tests/              pytest suite (api/, services/, repositories/, core/, models/)
scripts/            setup.sh, lint.sh, deploy.sh, rollback.sh, logs.sh, env.sh, backup.sh, offsite_backup.sh, restore.sh, assemble.py
deploy/             First-boot server setup, off-box backup configuration and its timer
templates/email/    Jinja2 email templates
```

## Hosting

The server needs a login user with Docker and Compose, rootless or not,
and `rsync`. `deploy/cloud-init.yaml` sets one up on a fresh Debian
server: an `admin` user for sudo and a `deploy` user without it, both
logging in with a key only, no root or password SSH, `ufw` open to SSH,
80 and 443 only, `fail2ban` on SSH, unattended security updates, and
rootless Docker for `deploy`. Put your public keys in it and paste it as
the provider's user data when creating the machine.

Deploy from your own machine:

```bash
cp .env.example .env.production   # fill in production values, never commit it
./scripts/deploy.sh deploy@203.0.113.10 api.example.com -p 2222 -i ~/.ssh/app_deploy --seed
```

It refuses placeholder or development settings, copies the project to
`~/<project>` on the server without git history or local settings,
writes `.env` there readable by the login user only, sets `APP_DOMAIN`,
hashes the dashboard password, builds, dumps the main database and
`POSTGRESQL_ADDITIONAL_DATABASE` to `backups/`, applies the migrations to
both, starts, and waits for every container to report healthy, then for
`https://<domain>/api/v1/ready`. A failed dump or migration stops it with the
old containers still running.
With a domain, `Traefik` gets a `Let's Encrypt` certificate, point its
DNS at the server first. With an IP address it runs on a self-signed
certificate, for trying a server out only. Run it again to deploy a new
version, issued certificates and the settings on the server are kept.

Pass `--seed` on the first deploy only. It creates the system tenant and
the `FIRST_SUPERUSER_*` account, and the `Metabase` role when its password is
set. Every later deploy leaves accounts alone, so a superuser removed on
purpose stays removed.

The old containers serve on the new schema until the new ones are up, and
after a rollback, so a migration has to work with the release before it. Add
a column or table in one release, and drop or rename one only in the release
after the code stopped using it.

Day two, from the same machine, with the same `user@host`, `-p` and `-i`:

- `rollback.sh` runs the images of an earlier release again, the previous one
  by default, `--list` shows what the server keeps. A deploy that came up
  healthy is recorded in `.releases` on the server and keeps its images, the
  last three. Which release runs is read from the images, so after a deploy
  that failed its health check a rollback goes back to the last healthy one.
  A rollback swaps images only: the compose files, configuration and settings
  stay at the newest deploy and migrations the newer release ran stay
  applied, so it is only safe while the older images run on all of those. A
  release is the commit, deploy from a clean tree or two releases share a
  name.
- `logs.sh [service] [-f] [-n COUNT]` reads the stack's logs.
- `env.sh list|get|set` shows the names of the server's settings, never their
  values in a listing, reads one, or sets one from standard input or a
  prompt, never an argument, and brings the stack up again, putting the old
  settings back if it does not come up. `deploy.sh` writes the file again
  from `.env.production`, so `set` changes that local file too, and a deploy
  from GitHub writes it from the `ENV_PRODUCTION` secret, update that as
  well.

`scripts/remote.sh` holds what these four share, `releases.sh` and
`environment.sh` run on the server.

To deploy on every merge to `main`, answer yes to `include_deploy_workflow`.
It adds `.github/workflows/deploy.yml`, which runs `deploy.sh` in a
`production` environment of the repository. Set the secrets `DEPLOY_HOST`
(`user@host`), `DEPLOY_DOMAIN`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS` (the
server's line from `ssh-keyscan`) and `ENV_PRODUCTION` (the contents of
`.env.production`) on it, and `DEPLOY_PORT` as a variable if SSH is not on
22. Run the first deploy by hand with `--seed`, it creates the first
superuser, the dashboard login and certificates, which later deploys from the
workflow leave where the server keeps them. The job runs for `main` only, also when started by hand, and the
environment should allow deployments from `main` only too. Add required
reviewers to the environment to gate every deploy. When the project is nested
in a larger repository, its environment is `<folder>-production` and its
runs queue apart from the other projects'.

Docker publishes ports past `ufw` unless it runs rootless. The compose
files publish the infrastructure on `127.0.0.1`, keep any port added
later there too unless it is meant to be public.

To run the nightly off-box backup, write `deploy/backup.env` on the
server, then install `deploy/backup.service` and `deploy/backup.timer` as
user units of the login user, the steps are at the top of
`deploy/backup.service`. Deploys keep `deploy/backup.env` in place.

## Backups

`backup.sh` dumps the main database, and the additional one when it is set,
to `backups/`, on the same disk as the database, so on its own it survives a bad migration and nothing else.
`offsite_backup.sh` takes a fresh dump and has restic push it, with the
storage volume when there is one, encrypted to a repository off the
machine, configured in `deploy/backup.env`. `deploy/backup.timer` runs it
nightly. `restore.sh` pulls a snapshot back and loads it into a new
database beside the live one, never over it, and
`POSTGRESQL_DATABASE=<additional database> ./scripts/restore.sh` does the same
for the additional one.

Rehearse the restore on a throwaway machine on a schedule. A backup that
has never been restored is a hope, not a backup. Keep a copy of
`RESTIC_PASSWORD` off the machine: without it the repository is
unreadable.

## Key commands

```bash
# Development server
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Start all services, the app, worker and beat included, the base file
# alone only starts the infrastructure
docker compose -f docker-compose.yml -f docker-compose.app.yml up -d

# Tests
uv run pytest
uv run pytest tests/api/test_auth.py -xvs   # single file
uv run pytest -m "not slow"                  # skip integration tests

# Lint and format
./scripts/lint.sh --fix
uv run ruff check app/ tests/
uv run ruff format app/ tests/

# Type checking
uv run mypy app/ --config-file mypy-ci.toml

# Database migrations
uv run alembic revision --autogenerate -m "Add users table"
uv run alembic upgrade head
uv run alembic downgrade -1

# Celery
uv run celery -A app.celery_app worker --loglevel=info
uv run celery -A app.celery_app beat --loglevel=info

# Setup and sync
./scripts/setup.sh
# Requires clean git status and `copier` installed.
./scripts/synchronize.sh
# Change a generation option on the way, any `copier.yml` question.
./scripts/synchronize.sh --data include_redbeat=true
```

`YAP_SYNC=1 ./scripts/setup.sh` skips Docker, migrations and seeding. It still ensures `.env` exists, generates the TLS certificates, runs `uv sync` and installs the pre-commit hooks. Automatically set by `synchronize.sh`.

## Architecture patterns

- **Layered**: api → services → repositories → models. Never call repositories
  from route handlers; always go through a service.
- **Dependency injection**: Type aliases in `dependencies.py`, `CurrentUser`,
  `SuperuserUser`, `SessionDependency`, `AccessTokenDependency`, `AnyAuth`.
- **Custom exceptions**: Each service defines its own exception hierarchy
  (e.g. `AuthenticationError`, `InvalidCredentialsError`). API layer catches
  and converts to HTTP responses.
- **Async everywhere**: All database, Redis, and HTTP calls are async.
- **Multi-database routing**: An `X-Database-Mode` header sets a `contextvars.ContextVar`
  that `get_async_session()` reads to route requests to an additional PostgreSQL database.
  Unknown modes are rejected with 400. Alembic builds its own engine from the settings,
  so `deploy.sh` migrates the additional database by naming it, and so do you locally:
  `POSTGRESQL_DATABASE=<additional database> uv run alembic upgrade head`. The additional database failure is non-fatal
  during startup so boot succeeds when it has not been provisioned yet.
- **Structured logging**: `get_logger("module.name")` with `logger.info("event", key=value)`.
- **UUIDv7 primary keys**: Time-sortable, 128-bit, generated by `uuid7()`.

## Conventions

- Python 3.14, `uv` package manager.
- Full descriptive variable names, no abbreviations (`reference` not `ref`).
- Google-style docstrings: `Args:`, `Returns:`, `Raises:`, `Example:`.
- `from __future__ import annotations` at the top of every module.
- Before changing or upgrading code that uses `FastAPI`, `SQLModel` or `Typer`, run `uvx library-skills@0.0.22 --yes --all --claude` after `uv sync`. It links the skills these libraries ship into `.agents/skills` and `.claude/skills`, and their upgrade guides win over what an agent remembers.
- `SQLModel` before `SQLAlchemy`: import `select`, `col`, `func`, `Index`, `CheckConstraint`, `update`, `delete` and every other name `sqlmodel` exports from it, take `AsyncSession` from `sqlmodel.ext.asyncio.session`, and query with `session.exec()`, which returns models without `.scalars()`. `SQLAlchemy` is for what `SQLModel` lacks: the async engine and session factories, `event`, `NullPool`, `IntegrityError`, the `PostgreSQL` `insert`, `relationship()` inside `sa_relationship` when the other model is in another file, and `execute()` for `text()` and bare tables.
- `ruff` for linting (single-line imports, double quotes, LF).
- `mypy-ci.toml` for CI type checking.
- Pre-commit hooks enforce formatting, type checking, and private key and AWS credential detection.
- Commit messages: imperative mood, descriptive, prefixed with scope if needed.
